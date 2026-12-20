"""Print a read-only local Revit window snapshot. Does not connect to the add-in."""
import asyncio
import json

from revit_harness.models import configured_keys
from revit_harness.revit_dialogs import Dialogs


async def main():
    scan = await Dialogs().read(configured_keys().values())
    print(json.dumps({"processes": list(scan.processes), "revit_dialog": scan.record}))


if __name__ == "__main__":
    asyncio.run(main())
