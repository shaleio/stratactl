from strata.commands import _common


def run(settings, args) -> int:
    return _common.launch(
        settings,
        action="uninstall",
        module_spec=args.module,
        version="installed",
        cli_source="customer_s3",
        env_name=getattr(args, "env", None) or "dev",
        assume_yes=getattr(args, "yes", False),
        delete_data=getattr(args, "delete_data", False),
        leave_modules=getattr(args, "leave_modules", False),
    )
