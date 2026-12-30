fn main() {
    let args = std::env::args_os().skip(1).map(|a| a.to_string_lossy().into_owned());
    std::process::exit(siso_lease_d::cli::main(args.collect()));
}
