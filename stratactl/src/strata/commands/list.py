from strata.aws import session as aws_session
from strata.registry import installs


def run(settings, args) -> int:
    sess = aws_session.make_session(settings)
    items = installs.list_all(sess, settings.customer.install_table)
    if not items:
        print("no modules installed.")
        return 0

    rows = sorted(items, key=lambda i: i.get("module_id", ""))
    width = max(len(r.get("module_id", "")) for r in rows)
    print(f"{'MODULE'.ljust(width)}  {'VERSION':10}  {'STATUS':13}  LAST JOB")
    for r in rows:
        line = (f"{r.get('module_id', '').ljust(width)}  "
                f"{str(r.get('version', '-')):10}  "
                f"{str(r.get('status', '-')):13}  "
                f"{r.get('last_job', '-')}")
        lineage = r.get("facies")
        if isinstance(lineage, dict) and lineage.get("facies_id"):
            # An independently deployed copy: say so, and where it came from.
            line += f"  [Facies] [{lineage.get('root_origin_module_id') or lineage.get('origin_module_id')}]"
        print(line)
    for r in rows:
        if r.get("status") == installs.REMOVE_FAILED:
            print(f"\n{r['module_id']}: its uninstall stopped part way, so it no longer works. Finish with: "
                  f"stratactl uninstall {r['module_id']}")
        elif r.get("status") == installs.REMOVING:
            print(f"\n{r['module_id']}: an uninstall is running. If its job ({r.get('last_job', '-')}) has ended, it was "
                  f"cut off: run stratactl uninstall {r['module_id']} again.")
    return 0
