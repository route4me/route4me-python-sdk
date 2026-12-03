# Released API compatibility report

CI compares the candidate wheel with the pinned stable PyPI wheel recorded in
`.github/api-compatibility/baseline.json`. The baseline requirement includes its
SHA-256 digest; downloads must match it. Both wheels run under Python 3.12 in
separate virtual environments, outside the source checkout. The candidate's
resolved runtime dependency versions are reused for the baseline and recorded in
the report artifact.

The **Released API compatibility report** job tests the checker with offline
fixtures, then collects public exports, aliases, constructors and public method
signatures. Collection disables network sockets before importing the SDK. It
never calls a resource method or needs an API key. Candidate collection follows
the baseline surface so a removed module or export cannot disappear silently.

The job summary and `api-compatibility-report` artifact identify both wheel
filenames, versions and SHA-256 digests. Diagnostics name the exact public symbol
and distinguish rejected calls or removed exports from changed defaults that
need maintainer review. New methods and optional arguments are compatible.

This starts in **reporting mode**: contract differences do not fail CI or become
a merge requirement. Broken setup, baseline collection or checker fixtures fail
visibly; candidate import failures are reported as incompatible public symbols.
Review the report before
release and document intentional differences. Signature compatibility does not
prove unchanged response formats, validation, exceptions or other runtime
semantics; the offline SDK regression suite remains necessary.

To refresh the baseline, select a stable, non-yanked PyPI release and update both
`baseline.json` and `requirements-baseline.txt` with its exact wheel URL and
SHA-256 digest from PyPI. Review the resulting hosted report before merging the
new baseline. Never substitute a mutable version range or silently accept a
different artifact. Preserve the previous baseline in Git history so earlier
reports remain reproducible.
