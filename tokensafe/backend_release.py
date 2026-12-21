"""The backend release the engine ships against.

Every place that names a backend artifact — the `go get` pin for the Go adapter,
the `~/.tokensafe/sidecars` content hashes, and the brief that tells an agent how
to activate a backend — reads this tag, so a release bumps one string instead of
chasing literals that silently point at an older certified build.
"""

from __future__ import annotations

# Backend tag (`vX.Y.Z`); the Go module resolves against the matching `go/vX.Y.Z`,
# which the backend release workflow creates alongside it.
BACKEND_RELEASE_TAG = "v0.23.23"

# Wire version that tag speaks. Printed in briefs so an agent never mixes a
# backend release with an older protocol line.
BACKEND_WIRE_VERSION = "1.11.0"

# npm release of `tokensafe-backend-node` that ships the same adapters. The
# package has its own semver line (`node/package.json`), so it is pinned
# separately from the Go tag; `tokensafe inject` installs exactly this version.
BACKEND_NPM_VERSION = "0.17.11"

# NuGet release of `TokenSafe.Oumv.AspNetCore`. It has its own semver line too
# (`dotnet/src/TokenSafe.Oumv/TokenSafe.Oumv.csproj`), so tying it to the Go tag
# would ask NuGet for a version that does not exist.
BACKEND_DOTNET_VERSION = "0.9.8"
