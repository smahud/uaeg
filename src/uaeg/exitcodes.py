"""UAEG CLI exit-code contract (B5, enterprise program 2026-12-13).

Machine-distinguishable failure classes for the operator interface. The
legacy commands keep their historical codes (0 ok / 1 failure / 2 usage /
130 interrupted) for backward compatibility; the modern operations
commands (update / repair / rollback / service / doctor) use this table
exactly, and ``uaeg --help`` documents both.

Delegation note: ``uaeg update`` / ``uaeg repair`` / ``uaeg rollback``
delegate to the trusted bootstrap (upgrade.sh) and the versioned updater;
those tools' own documented codes (0 ok, 1 error, 2 rolled back,
3 not installed, 5 downgrade refused) are PROPAGATED unchanged so
automation can rely on one vocabulary per layer, and this module's codes
cover the CLI-level failures (missing bootstrap, invalid arguments,
permission and database problems).
"""

from __future__ import annotations

EXIT_OK = 0            # success
EXIT_FAILURE = 1       # generic failure (legacy commands)
EXIT_USAGE = 2         # invalid arguments / usage error (argparse convention)
EXIT_CONFIG = 3        # configuration missing, unreadable or invalid
EXIT_MISSING_DEP = 4   # required component/tool not present
EXIT_PERMISSION = 5    # operation requires privileges it does not have
EXIT_NETWORK = 6       # network / release-channel failure
EXIT_INTEGRITY = 7     # signature / hash verification failure
EXIT_SERVICE = 8       # service operation failure
EXIT_DATABASE = 9      # database failure / corruption
EXIT_RECOVERY = 10     # backup / rollback / restore failure

#: Human-readable table for `uaeg --help` and the CLI reference docs.
EXIT_CODE_TABLE = (
    (EXIT_OK, "success"),
    (EXIT_USAGE, "invalid arguments or usage error"),
    (EXIT_CONFIG, "configuration error (missing, unreadable, invalid)"),
    (EXIT_MISSING_DEP, "required component missing (e.g. upgrade bootstrap)"),
    (EXIT_PERMISSION, "insufficient privileges for the operation"),
    (EXIT_NETWORK, "network / release channel failure"),
    (EXIT_INTEGRITY, "signature or artifact hash verification failure"),
    (EXIT_SERVICE, "service operation failure"),
    (EXIT_DATABASE, "database failure or corruption"),
    (EXIT_RECOVERY, "backup / rollback / restore failure"),
)
