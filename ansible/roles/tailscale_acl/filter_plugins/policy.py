"""Show what a new tailnet policy would change."""

import difflib


def unified_diff(old, new):
    """Return the differences as a list of lines, empty when there are none."""
    return list(
        difflib.unified_diff(
            str(old).strip().splitlines(),
            str(new).strip().splitlines(),
            "policy in force",
            "new policy",
            lineterm="",
        )
    )


class FilterModule:
    def filters(self):
        return {"unified_diff": unified_diff}
