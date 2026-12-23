mod args;
pub mod boundaries;
mod commands;
mod config;
mod country_breakdown;
mod coverage;
mod failure;
mod observe;
mod paths;
#[expect(
    dead_code,
    reason = "#220 preparation and #221 fetched combinations consume this shared format"
)]
mod prepared;
mod registry;
mod settlements;
mod worker;

use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Instant;

use args::{
    CachedTableArgs, CountryTableArgs, DEFAULT_CACHE, DEFAULT_LEDGER, DatasetGridArgs, LedgerArgs,
    LogArgs, MapOutputArgs, SearchArgs, SweepArgs, TableArgs, WindowArgs, parse_radius,
    parse_share,
};
use clap::{Parser, Subcommand};
use commands::distance::distance_json;
use commands::grid::describe_grid;
use commands::search::{most_populous, population_at, smallest_for_share, sweep};
use commands::table::{build_table, query_table};
use config::Configuration;
use failure::{EXIT_FAILURE, Failure};
use observe::StderrLog;
use popcircles::geodesy::RadiusKm;
use popcircles::smallest::Share;
use popcircles::table::cache::Cache;

/// Without an `about`, clap falls back to the description of the struct `Cli` flattens, and what a user
/// read first was `LogArgs`'s reasoning, which this `about` is what closed.
#[derive(Parser, Debug)]
#[command(
    name = "popcircles",
    version,
    about = "Find the smallest circle on the globe containing a given share of world population, by \
             great-circle radius rather than by area on a projected map."
)]
struct Cli {
    #[command(flatten)]
    log: LogArgs,
    /// Optional configuration file layered over data/config.toml.
    #[arg(long, global = true, value_name = "PATH")]
    config: Option<PathBuf>,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand, Debug, Clone)]
enum Command {
    /// Great-circle distance between two coordinates, in kilometres.
    Distance {
        #[arg(allow_negative_numbers = true)]
        from_lat: f64,
        #[arg(allow_negative_numbers = true)]
        from_lon: f64,
        #[arg(allow_negative_numbers = true)]
        to_lat: f64,
        #[arg(allow_negative_numbers = true)]
        to_lon: f64,
    },
    /// Raster grid geometry.
    Grid {
        #[command(subcommand)]
        command: GridCommand,
    },
    /// List countries and find per-country population circles.
    Country {
        #[command(subcommand)]
        command: CountryCommand,
    },
    /// Download registered application data explicitly.
    Data {
        #[command(subcommand)]
        command: DataCommand,
    },
    /// The summation table and its on-disk cache.
    Table {
        #[command(subcommand)]
        command: TableCommand,
    },
    /// Render a map from a saved circle result document.
    Map {
        /// Published circle result document to render.
        #[arg(long, value_name = "PATH")]
        input: PathBuf,
        /// Destination PNG; defaults beside the input document.
        #[arg(long, value_name = "PATH")]
        output: Option<PathBuf>,
        /// Map projection.
        #[arg(long, default_value = "plate-carree")]
        projection: String,
        /// Omit coastline data from the map.
        #[arg(long)]
        no_coastlines: bool,
    },
    /// The population inside a circle of a given ground radius about a coordinate.
    PopulationAt {
        #[command(flatten)]
        cached: CachedTableArgs,
        /// The circle's centre. It is snapped to the centre of the cell containing it, which the document
        /// publishes beside the coordinate asked for.
        #[arg(long, allow_negative_numbers = true)]
        lat: f64,
        #[arg(long, allow_negative_numbers = true)]
        lon: f64,
        /// The circle's ground radius: a great-circle arc on the sphere, never a distance in degrees.
        #[arg(long, allow_negative_numbers = true, value_parser = parse_radius)]
        radius_km: RadiusKm,
    },
    /// The most populous circle of a fixed ground radius, over every cell centre of the grid.
    MostPopulous {
        #[command(flatten)]
        cached: CachedTableArgs,
        /// The circle's ground radius: a great-circle arc on the sphere, never a distance in degrees.
        #[arg(long, allow_negative_numbers = true, value_parser = parse_radius)]
        radius_km: RadiusKm,
        #[command(flatten)]
        search: SearchArgs,
        #[command(flatten)]
        map_output: MapOutputArgs,
    },
    /// The smallest circle whose population reaches a share of the table's own total.
    SmallestForShare {
        #[command(flatten)]
        cached: CachedTableArgs,
        /// The share to reach, in whole percent. A hundred is everyone the table holds.
        #[arg(long, value_parser = parse_share)]
        share: Share,
        #[command(flatten)]
        search: SearchArgs,
        #[command(flatten)]
        ledger: LedgerArgs,
        #[command(flatten)]
        map_output: MapOutputArgs,
    },
    /// The smallest circle for each of a range of shares, over one ledger.
    Sweep {
        #[command(flatten)]
        cached: CachedTableArgs,
        #[command(flatten)]
        shares: SweepArgs,
        #[command(flatten)]
        search: SearchArgs,
        #[command(flatten)]
        ledger: LedgerArgs,
    },
}

#[derive(Subcommand, Debug, Clone)]
enum DataCommand {
    /// Download one registered dataset into the application data root.
    Get {
        /// Exact key from data/registry.toml; without it, get the configured default set.
        #[arg(long, value_name = "KEY")]
        dataset: Option<String>,
    },
}

#[derive(Subcommand, Debug, Clone)]
enum GridCommand {
    /// Describe a north-up grid without reading any raster.
    Describe {
        #[command(flatten)]
        grid: DatasetGridArgs,
    },
}

#[derive(Subcommand, Debug, Clone)]
enum CountryCommand {
    /// List available countries from the selected combination's boundary source.
    List {
        /// Combination ID; defaults to the configured country combination.
        #[arg(long)]
        combination: Option<String>,
        /// Prepared resolution; defaults to that combination's default resolution.
        #[arg(long)]
        resolution: Option<u32>,
    },
    /// List configured population and boundary source combinations.
    Combinations,
    /// Prepare one configured country combination for local use.
    Prepare {
        /// Combination ID; defaults to the configured country combination.
        #[arg(long)]
        combination: Option<String>,
        /// Prepared resolution; defaults to that combination's default resolution.
        #[arg(long)]
        resolution: Option<u32>,
        /// Replace the currently published prepared generation.
        #[arg(long)]
        replace: bool,
    },
    /// Fetch one configured prepared country combination from its remote location.
    Fetch {
        /// Combination ID; defaults to the configured country combination.
        #[arg(long)]
        combination: Option<String>,
        /// Prepared resolution; defaults to that combination's default resolution.
        #[arg(long)]
        resolution: Option<u32>,
        /// Replace an existing prepared bundle after the fetched bundle is verified.
        #[arg(long)]
        replace: bool,
    },
    /// Find the smallest population circle for one registered country.
    Smallest {
        /// Exact country feature identifier or unique English name.
        #[arg(long)]
        country: String,
        /// The share of this country's population to reach, in whole percent.
        #[arg(long, value_parser = parse_share)]
        share: Share,
        #[command(flatten)]
        table: CountryTableArgs,
        #[command(flatten)]
        search: SearchArgs,
        /// Country-specific resume ledger. Defaults to `out/countries/<ID>.json`.
        #[arg(long)]
        ledger: Option<PathBuf>,
        #[command(flatten)]
        map_output: MapOutputArgs,
    },
    /// Sweep requested shares over selected countries, resuming one ledger per country.
    Sweep {
        /// Exact country feature identifier or unique English name; may be repeated.
        #[arg(long = "country", required = true)]
        countries: Vec<String>,
        #[command(flatten)]
        shares: SweepArgs,
        #[command(flatten)]
        table: CountryTableArgs,
        #[command(flatten)]
        search: SearchArgs,
        /// Directory for country-specific resume ledgers. Defaults to `out/countries` in a checkout
        /// and under the user data root when installed.
        #[arg(
            long,
            default_value = "__popcircles_default_country_ledgers__",
            hide_default_value = true
        )]
        ledger_dir: PathBuf,
    },
}

#[derive(Subcommand, Debug, Clone)]
enum TableCommand {
    /// Build a summation table from a registered dataset and publish it to the cache.
    Build {
        /// Dataset to build from; defaults to the configured population dataset.
        #[arg(long)]
        dataset: Option<String>,
        #[command(flatten)]
        grid: args::GridArgs,
        /// Override the registered Float32 nodata sentinel.
        #[arg(long, allow_negative_numbers = true)]
        nodata: Option<f32>,
        /// Override the registered coordinate reference system.
        #[arg(long)]
        epsg: Option<u16>,
        #[command(flatten)]
        table: TableArgs,
    },
    /// Query a cached table for the population of a rectangle, reading it by mmap.
    Query {
        #[command(flatten)]
        cached: CachedTableArgs,
        #[command(flatten)]
        window: WindowArgs,
    },
}

fn main() -> ExitCode {
    // The first statement, before argument parsing: elapsed is measured from the process
    // started, and a clock started after `Cli::parse()` and the install is not that.
    let started = Instant::now();
    if std::env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("--worker")) {
        return worker::run(started);
    }
    let cli = Cli::parse();
    StderrLog::install(started, cli.log.log_level);

    let roots = crate::paths::RuntimePaths::discover();
    match run(cli.command, cli.config.as_deref(), &roots, true) {
        Ok(json) => {
            println!("{json}");
            ExitCode::SUCCESS
        }
        Err(failure) => {
            eprintln!("{}", failure.message);
            ExitCode::from(failure.code)
        }
    }
}

fn run(
    command: Command,
    config_path: Option<&std::path::Path>,
    roots: &crate::paths::RuntimePaths,
    presentation: bool,
) -> Result<String, Failure> {
    let rebuild_invalid_world_cache = matches!(
        &command,
        Command::MostPopulous { cached, .. } | Command::SmallestForShare { cached, .. }
            if cached.table.cache == std::path::Path::new(DEFAULT_CACHE)
    );
    let command = user_data_defaults(command, roots);
    let command = select_world_dataset(command, config_path)?;
    let combined_map = combined_map_request(&command);
    prepare_world_search_table(&command, rebuild_invalid_world_cache)?;
    let needs_coverage = matches!(
        &command,
        Command::MostPopulous { .. }
            | Command::SmallestForShare { .. }
            | Command::Country {
                command: CountryCommand::Smallest { .. }
            }
    );
    let document = dispatch(command, config_path, roots)?;
    let document = if presentation && needs_coverage {
        coverage::enrich_document(&document, &roots.private_runtime(), roots)?
    } else {
        document
    };
    if presentation && let Some(request) = combined_map {
        let map_path = commands::map::save_combined(
            &document,
            &request.stem,
            request.output.as_deref(),
            request.map_output.as_deref(),
            roots,
        )?;
        eprintln!("Map saved to {}", map_path.display());
    }
    Ok(document)
}

struct CombinedMapRequest {
    stem: String,
    output: Option<PathBuf>,
    map_output: Option<PathBuf>,
}

fn combined_map_request(command: &Command) -> Option<CombinedMapRequest> {
    let (stem, options) = match command {
        Command::MostPopulous {
            radius_km,
            map_output,
            ..
        } if map_output.map => (format!("most-populous-{}km", radius_km.km()), map_output),
        Command::SmallestForShare {
            share, map_output, ..
        } if map_output.map => (
            format!("smallest-for-share-{}", format_share_percent(*share)),
            map_output,
        ),
        Command::Country {
            command: CountryCommand::Smallest {
                share, map_output, ..
            },
        } if map_output.map => (
            format!("smallest-for-share-{}", format_share_percent(*share)),
            map_output,
        ),
        _ => return None,
    };
    Some(CombinedMapRequest {
        stem,
        output: options.output.clone(),
        map_output: options.map_output.clone(),
    })
}

fn format_share_percent(share: Share) -> String {
    format!("{:.0}", share.get() * 100.0)
}

fn prepare_world_search_table(command: &Command, rebuild_invalid: bool) -> Result<(), Failure> {
    let (Command::MostPopulous { cached, .. } | Command::SmallestForShare { cached, .. }) = command
    else {
        return Ok(());
    };
    let cache = Cache::new(&cached.table.cache);
    match commands::CachedTable::open(cached) {
        Ok(_) => return Ok(()),
        Err(error)
            if !rebuild_invalid
                && cache.header_path().exists()
                && cache.payload_path().exists() =>
        {
            return Err(error);
        }
        Err(_) => {}
    }

    let dataset = cached.grid.dataset.as_deref().ok_or_else(|| {
        Failure::bad_input("a population dataset must be selected before building a search table")
    })?;
    log::info!(
        "no valid table at {}; building one from local dataset `{dataset}`",
        cached.table.cache.display()
    );
    build_table(dataset, cached.grid.grid, None, None, &cached.table).map(|_| ())
}

fn user_data_defaults(mut command: Command, roots: &crate::paths::RuntimePaths) -> Command {
    let resolve = |path: &mut PathBuf, sentinel: &str, default: &str| {
        if path == std::path::Path::new(sentinel) {
            *path = if roots.installed {
                roots.data_root.join(default)
            } else {
                PathBuf::from(default)
            };
        }
    };
    match &mut command {
        Command::Table {
            command:
                TableCommand::Build { table, .. }
                | TableCommand::Query {
                    cached: CachedTableArgs { table, .. },
                    ..
                },
        } => resolve(&mut table.cache, DEFAULT_CACHE, "out/table"),
        Command::PopulationAt { cached, .. }
        | Command::MostPopulous { cached, .. }
        | Command::SmallestForShare { cached, .. }
        | Command::Sweep { cached, .. } => {
            resolve(&mut cached.table.cache, DEFAULT_CACHE, "out/table");
        }
        Command::Country {
            command: CountryCommand::Sweep { ledger_dir, .. },
        } => resolve(
            ledger_dir,
            "__popcircles_default_country_ledgers__",
            "out/countries",
        ),
        _ => {}
    }
    match &mut command {
        Command::SmallestForShare { ledger, .. } | Command::Sweep { ledger, .. } => {
            resolve(&mut ledger.ledger, DEFAULT_LEDGER, "out/radii.json");
        }
        _ => {}
    }
    command
}

fn dispatch(
    command: Command,
    config_path: Option<&std::path::Path>,
    roots: &crate::paths::RuntimePaths,
) -> Result<String, Failure> {
    match command {
        Command::Distance {
            from_lat,
            from_lon,
            to_lat,
            to_lon,
        } => distance_json(from_lat, from_lon, to_lat, to_lon).map_err(|error| Failure {
            code: EXIT_FAILURE,
            message: format!("{error:?}"),
        }),
        Command::Grid {
            command: GridCommand::Describe { grid },
        } => describe_grid(&grid),
        Command::Country { command } => dispatch_country(command, config_path, roots),
        Command::Data { command } => match command {
            DataCommand::Get { dataset } => commands::data::get(roots, dataset.as_deref()),
        },
        Command::Table {
            command:
                TableCommand::Build {
                    dataset,
                    grid,
                    nodata,
                    epsg,
                    table,
                },
        } => {
            let dataset = selected_population_dataset(config_path, dataset.as_deref())?;
            build_table(&dataset, grid, nodata, epsg, &table)
        }
        Command::Table {
            command: TableCommand::Query { cached, window },
        } => query_table(&cached, window.window()),
        Command::Map {
            input,
            output,
            projection,
            no_coastlines,
        } => commands::map::render(
            &commands::map::MapArgs {
                input,
                output,
                projection,
                no_coastlines,
            },
            roots,
        ),
        Command::PopulationAt {
            cached,
            lat,
            lon,
            radius_km,
        } => population_at(&cached, lat, lon, radius_km),
        Command::MostPopulous {
            cached,
            radius_km,
            search,
            ..
        } => most_populous(&cached, radius_km, search),
        Command::SmallestForShare {
            cached,
            share,
            search,
            ledger,
            ..
        } => smallest_for_share(&cached, share, search, &ledger),
        Command::Sweep {
            cached,
            shares,
            search,
            ledger,
        } => sweep(&cached, shares, search, &ledger),
    }
}

fn dispatch_country(
    command: CountryCommand,
    config_path: Option<&std::path::Path>,
    roots: &crate::paths::RuntimePaths,
) -> Result<String, Failure> {
    match command {
        CountryCommand::List {
            combination,
            resolution,
        } => commands::country::list(config_path, combination.as_deref(), resolution),
        CountryCommand::Combinations => commands::country::list_combinations(config_path),
        CountryCommand::Prepare {
            combination,
            resolution,
            replace,
        } => commands::country::prepare(config_path, combination.as_deref(), resolution, replace),
        CountryCommand::Fetch {
            combination,
            resolution,
            replace,
        } => commands::country::fetch(
            config_path,
            combination.as_deref(),
            resolution,
            replace,
            roots,
        ),
        CountryCommand::Smallest {
            country,
            share,
            table,
            search,
            ledger,
            ..
        } => commands::country::smallest(
            config_path,
            &country,
            share,
            &table,
            search,
            ledger.as_deref(),
            roots.installed.then_some(roots.data_root.as_path()),
        ),
        CountryCommand::Sweep {
            countries,
            shares,
            table,
            search,
            ledger_dir,
        } => commands::country::sweep(config_path, &countries, shares, &table, search, &ledger_dir),
    }
}

fn select_world_dataset(
    command: Command,
    config_path: Option<&std::path::Path>,
) -> Result<Command, Failure> {
    let command = match command {
        Command::PopulationAt {
            mut cached,
            lat,
            lon,
            radius_km,
        } => {
            cached.grid.dataset = Some(selected_population_dataset(
                config_path,
                cached.grid.dataset.as_deref(),
            )?);
            Command::PopulationAt {
                cached,
                lat,
                lon,
                radius_km,
            }
        }
        Command::MostPopulous {
            mut cached,
            radius_km,
            search,
            map_output,
        } => {
            cached.grid.dataset = Some(selected_population_dataset(
                config_path,
                cached.grid.dataset.as_deref(),
            )?);
            Command::MostPopulous {
                cached,
                radius_km,
                search,
                map_output,
            }
        }
        Command::SmallestForShare {
            mut cached,
            share,
            search,
            ledger,
            map_output,
        } => {
            cached.grid.dataset = Some(selected_population_dataset(
                config_path,
                cached.grid.dataset.as_deref(),
            )?);
            Command::SmallestForShare {
                cached,
                share,
                search,
                ledger,
                map_output,
            }
        }
        Command::Sweep {
            mut cached,
            shares,
            search,
            ledger,
        } => {
            cached.grid.dataset = Some(selected_population_dataset(
                config_path,
                cached.grid.dataset.as_deref(),
            )?);
            Command::Sweep {
                cached,
                shares,
                search,
                ledger,
            }
        }
        command => command,
    };
    Ok(command)
}

fn selected_population_dataset(
    config_path: Option<&std::path::Path>,
    explicit: Option<&str>,
) -> Result<String, Failure> {
    let config =
        Configuration::load(config_path).map_err(|error| Failure::bad_input(error.to_string()))?;
    let dataset = config.population_dataset(explicit).to_owned();
    crate::registry::Registry::load(std::path::Path::new(crate::registry::REGISTRY_PATH))
        .and_then(|registry| registry.raster(&dataset))
        .map_err(|error| Failure::registry(&error))?;
    Ok(dataset)
}

// unwrap and expect are both warn at workspace level and lint:rust runs --all-targets, so tests need
// this narrow exemption; docs/ai/code.md allows both in tests. Both are load-bearing here, unlike the
// other test modules in this crate: the flag-list helper unwraps and the parser assertions expect.
#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use log::LevelFilter;

    use super::*;

    /// The six grid flags and the three cache ones every cached-table command takes, so a test naming a
    /// command spells out only what is its own.
    fn cached_table_flags() -> [&'static str; 14] {
        [
            "--width",
            "4",
            "--height",
            "3",
            "--origin-lat",
            "90",
            "--origin-lon",
            "-180",
            "--lon-step",
            "90",
            "--lat-step",
            "-60",
            "--digest",
            "0x1",
        ]
    }

    #[test]
    fn installed_cache_default_moves_to_user_data_but_explicit_relative_path_does_not() {
        let roots = crate::paths::RuntimePaths {
            support_root: PathBuf::from("/prefix/share/popcircles"),
            data_root: PathBuf::from("/user data/popcircles"),
            installed: true,
        };
        let command = |cache: &str| Command::Table {
            command: TableCommand::Build {
                dataset: None,
                grid: args::GridArgs::default(),
                nodata: None,
                epsg: None,
                table: TableArgs {
                    cache: PathBuf::from(cache),
                    decimate: 1,
                },
            },
        };

        let Command::Table {
            command: TableCommand::Build { table, .. },
        } = user_data_defaults(command(DEFAULT_CACHE), &roots)
        else {
            unreachable!("the table build command remains selected")
        };
        assert_eq!(table.cache, roots.data_root.join("out/table"));

        let Command::Table {
            command: TableCommand::Build { table, .. },
        } = user_data_defaults(command("out/table"), &roots)
        else {
            unreachable!("the table build command remains selected")
        };
        assert_eq!(table.cache, PathBuf::from("out/table"));
    }

    #[test]
    fn a_radius_that_is_not_a_length_is_refused_by_the_parser() {
        // At the parser, which is what makes it exit 2 without a cache being opened: `RadiusKm::new` holds
        // the two checks and clap reports whichever one fired.
        assert!(parse_radius("-1").is_err());
        assert!(parse_radius("nan").is_err());
        assert!(parse_radius("inf").is_err());
        assert!(parse_radius("wide").is_err());
        // Zero is a radius — the circle is its own centre cell — and so is a figure past half the globe.
        assert_eq!(parse_radius("0"), Ok(RadiusKm::new(0.0).unwrap()));
        assert_eq!(parse_radius("20016"), Ok(RadiusKm::new(20_016.0).unwrap()));

        let negative = Cli::try_parse_from(
            ["popcircles", "population-at"]
                .into_iter()
                .chain(cached_table_flags())
                .chain(["--lat", "0", "--lon", "0", "--radius-km", "-1"]),
        );
        assert!(negative.is_err());
    }

    #[test]
    fn search_spacing_is_automatic_or_a_positive_override() {
        use std::num::NonZeroU32;
        for (command, parameters) in [
            ("most-populous", vec!["--radius-km", "3000"]),
            ("smallest-for-share", vec!["--share", "50"]),
            ("sweep", vec!["--from", "10", "--to", "30", "--step", "10"]),
        ] {
            for (override_flags, expected) in [
                (vec![], None),
                (vec!["--spacing", "8"], NonZeroU32::new(8)),
                (vec!["--spacing", "4294967295"], NonZeroU32::new(u32::MAX)),
            ] {
                let parsed = Cli::try_parse_from(
                    ["popcircles", command]
                        .into_iter()
                        .chain(cached_table_flags())
                        .chain(parameters.clone())
                        .chain(override_flags),
                )
                .unwrap();
                let (Command::MostPopulous { search, .. }
                | Command::SmallestForShare { search, .. }
                | Command::Sweep { search, .. }) = parsed.command
                else {
                    panic!("a search command");
                };
                assert_eq!(search.spacing, expected);
            }
            let zero = Cli::try_parse_from(
                ["popcircles", command]
                    .into_iter()
                    .chain(cached_table_flags())
                    .chain(parameters)
                    .chain(["--spacing", "0"]),
            );
            assert_eq!(zero.unwrap_err().exit_code(), 2);
        }
    }

    #[test]
    fn the_level_is_taken_before_a_subcommand_and_after_it() {
        // What `global` on the argument buys: one declaration, accepted on either side of the subcommand
        // name, so no subcommand carries a copy of the flag.
        let before = Cli::try_parse_from([
            "popcircles",
            "--log-level",
            "debug",
            "distance",
            "0",
            "0",
            "0",
            "90",
        ])
        .expect("the flag is global");
        assert_eq!(before.log.log_level, LevelFilter::Debug);

        let after = Cli::try_parse_from([
            "popcircles",
            "distance",
            "0",
            "0",
            "0",
            "90",
            "--log-level",
            "warn",
        ])
        .expect("the flag is global");
        assert_eq!(after.log.log_level, LevelFilter::Warn);

        // The default is `info`, per box 5.
        let neither = Cli::try_parse_from(["popcircles", "distance", "0", "0", "0", "90"])
            .expect("the level defaults");
        assert_eq!(neither.log.log_level, LevelFilter::Info);
    }

    #[test]
    fn a_window_needs_all_four_bounds_or_none() {
        // The group is what makes a half-given window a usage error rather than a query over an extent
        // the caller did not mean.
        let none = Cli::try_parse_from([
            "popcircles",
            "table",
            "query",
            "--width",
            "4",
            "--height",
            "3",
            "--origin-lat",
            "90",
            "--origin-lon",
            "-180",
            "--lon-step",
            "90",
            "--lat-step",
            "-60",
            "--digest",
            "0x1",
        ]);
        assert!(none.is_ok(), "{none:?}");

        let half = Cli::try_parse_from([
            "popcircles",
            "table",
            "query",
            "--width",
            "4",
            "--height",
            "3",
            "--origin-lat",
            "90",
            "--origin-lon",
            "-180",
            "--lon-step",
            "90",
            "--lat-step",
            "-60",
            "--digest",
            "0x1",
            "--north",
            "90",
        ]);
        assert!(half.is_err());
    }
}
