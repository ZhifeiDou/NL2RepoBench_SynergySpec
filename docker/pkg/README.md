# Local SynergySpec packages

This directory is part of the Docker build context even when no local package
is staged. In that case the builder installs the exact `SS_VERSION` from the
npm registry.

For an unpublished build, place exactly one
`synergyspec-selfevolving-<SS_VERSION>.tgz` here and add its `sha256sum` line to
`SHA256SUMS`. Tarballs are intentionally ignored; the builder fails if the
matching checksum is absent, wrong, or ambiguous.

```bash
cd docker/pkg
sha256sum synergyspec-selfevolving-<SS_VERSION>.tgz > SHA256SUMS
```

The manifest is fail-closed in both directions: every staged tarball needs one
entry, and every non-comment entry must name a file that is present. Therefore
the committed clean-clone manifest contains comments only; a private pack and
its checksum entry are staged together as a deliberate local working-tree
change.
