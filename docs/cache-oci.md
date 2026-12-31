# Transfer cached OCI images

`linuxkit cache export` and `import` transfer selected cached images without a
registry. `linuxkit oci inspect` validates and describes an OCI tar archive
independently of the LinuxKit cache. Exports use standard OCI image layout,
with no LinuxKit-specific metadata files. Export and import preserve the original
image/index bytes, digests, and media types. Missing or corrupt content is an
error; these commands never pull a published replacement.

Use them to move images between machines or cache directories, keep offline
copies, or inspect images supplied as archives.

## Export and import

Explicitly select images already present in the LinuxKit cache. At least one
image reference is required: this does not export the entire cache.

```sh
linuxkit cache export --outfile images.tar \
  example.com/team/app:release \
  example.com/team/helper:release

linuxkit --cache /tmp/other-cache cache import images.tar
```

OCI export includes every referenced platform and attestation by default.
Multiple aliases for the same digest can be selected; shared blobs appear only
once. References are normalized to fully qualified names, including the default
registry and tag. The global `--cache` selects the source or destination cache.

Export requires the complete local graph. A cache populated by a platform-specific
pull may contain an index listing other platforms whose blobs have not been
pulled. Complete export fails until all referenced manifests, configs, and layers
are available locally.

To export only one runtime platform, explicitly supply `--platform`:

```sh
linuxkit cache export --platform linux/arm64 --outfile arm64.tar \
  example.com/team/app:release
```

This exports the selected image manifest, config, and layers, rather than the
original multi-platform index or its attestation siblings. Other platforms need
not be fully cached. Include `/variant` when necessary to select one image
unambiguously. An absent or ambiguous platform is an error. `--name NEW_REFERENCE`
can rename a single image in either all-platform or platform-specific OCI exports;
it does not change image blobs.

OCI is the default format. The existing `--format docker` and `--format filesystem`
outputs remain available, and each exports exactly one image. They default to
`linux/<host architecture>` and
accept `--platform` to select another platform. Neither output represents a
multi-platform OCI index. Existing filesystem/Docker export commands that omit
`--platform` retain their native-platform behavior.

Import validates the entire archive in a private temporary directory before
updating cache references. Importing the same reference and digest again is
allowed. A reference pointing to different content causes an error; use
`import --replace images.tar` only when replacement is intended. Unrelated cache
references remain available. The cache index is committed in one atomic rename. Import replaces references; it
does not assemble a multi-platform index from separate architecture archives.

Named roots must use `org.opencontainers.image.ref.name` or
`io.containerd.image.name`; import accepts archives from other OCI producers and
normalizes their image names. `--outfile -` writes to stdout, and `import -` reads
stdin. File outputs replace their destination only after a successful write.

Import makes images available to LinuxKit's cache. Docker and BuildKit use their
own image resolvers and need separate staging.

## Annotate an archive

Use repeatable `--annotation KEY=VALUE` options to add arbitrary string metadata
to the outer `index.json` when constructing an OCI archive:

```sh
linuxkit cache export --outfile images.tar \
  --annotation com.example.build.revision=abc123 \
  --annotation com.example.build.run=12345 \
  example.com/team/app:release
```

These annotations describe the archive as a whole. They do not modify the
referenced image-index blob, platform manifests, configs, layers, or their digests.
The tar's checksum changes. LinuxKit does not interpret annotation values.

Keys must be nonempty and unique among the supplied options; namespaced keys are
recommended. Values may be empty or contain commas and equals signs. Quote a
structured value as a string, for example:

```sh
--annotation 'com.example.details={"result":"ready","count":3}'
```

Annotations are supported only for OCI output. `oci inspect` reports them in its
top-level `annotations` map. Import installs image references and blobs; it does
not store archive-wide annotations in the cache. Supply annotations when creating
a new export if they should be present there.

## Inspect an archive

```sh
linuxkit oci inspect images.tar
linuxkit oci inspect images.tar > inspection.json
```

Inspection validates the full archive and prints JSON derived from its OCI
contents. The output has `schema_version: 1`, an optional `annotations` map from
the outer index, and an `images` array containing:

- `reference`: the normalized image name.
- `descriptor`: the root image/index descriptor, including digest, size, media
  type, and any descriptor annotations.
- `platforms`: runtime platforms, their manifest descriptors, and any image config
  `labels`.

Attestations remain in the OCI graph but are not listed as runtime platforms.
All labels are reported generically; images do not need LinuxKit-specific labels.
Inspection JSON is generated on demand and is not stored in the archive.
`oci inspect -` reads stdin. Inspection does not read or modify the LinuxKit cache.

## Format and validation limits

The archive is an uncompressed tar containing `oci-layout`, `index.json`, and
`blobs/sha256/*`. It supports OCI image manifests/indexes and Docker schema-2
manifests/lists inside OCI layout, including image-style attestations. All
referenced blobs must be materialized locally. Digest algorithms other than
SHA-256 and arbitrary non-image artifact root types are unsupported.

Validation checks descriptor sizes and digests, image platform/config agreement,
and manifest/config/layer completeness. It rejects unsafe or duplicate archive
paths, links, unexpected files, unreferenced blobs, and missing or corrupt content.
Manifest, config, and layout/index JSON have a 16 MiB size limit each. Layers stream
to disk and are hashed without loading them into memory; they are not unpacked or
executed.

Completeness follows index children, image configs, and layers. Subject/referrer
links and external URLs are preserved as metadata but are not fetched or traversed;
separately stored referrers must be handled by their producer. Integrity checks do
not establish that an image functions correctly. Inspection and import require
temporary disk space for the archive contents.
