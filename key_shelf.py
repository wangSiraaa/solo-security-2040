"""Inventory of public credential fingerprints and usage confirmations."""
import argparse
import json
import re
from pathlib import Path


def read_inventory(path):
    if not path.exists():
        return {"entries": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_inventory(path, inventory):
    pending = path.with_suffix(path.suffix + ".next")
    pending.write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


def find_version(inventory, service, revision):
    for item in inventory["entries"]:
        if (item["service"], item["revision"]) == (service, revision):
            return item
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", type=Path, default=Path("inventory.json"))
    actions = parser.add_subparsers(dest="action", required=True)
    stock = actions.add_parser("stock")
    stock.add_argument("service")
    stock.add_argument("revision")
    stock.add_argument("fingerprint")
    acknowledge = actions.add_parser("acknowledge")
    acknowledge.add_argument("service")
    acknowledge.add_argument("revision")
    acknowledge.add_argument("reader")
    history = actions.add_parser("history")
    history.add_argument("service")
    args = parser.parse_args()
    inventory = read_inventory(args.inventory)
    if args.action == "history":
        matching = [item for item in inventory["entries"] if item["service"] == args.service]
        print(json.dumps(matching))
        return
    item = find_version(inventory, args.service, args.revision)
    if args.action == "stock":
        if item or not re.fullmatch(r"[0-9a-f]{64}", args.fingerprint):
            raise SystemExit("expected a new version and a SHA-256 public fingerprint")
        item = dict(service=args.service, revision=args.revision,
                    fingerprint=args.fingerprint, checked_by=[])
        inventory["entries"].append(item)
    else:
        if item is None:
            raise SystemExit("unknown credential version")
        if args.reader not in item["checked_by"]:
            item["checked_by"].append(args.reader)
    save_inventory(args.inventory, inventory)
    print(json.dumps(item))


if __name__ == "__main__":
    main()
