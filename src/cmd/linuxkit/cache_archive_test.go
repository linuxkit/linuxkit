package main

import (
	"archive/tar"
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/types"
	cachepkg "github.com/linuxkit/linuxkit/src/cmd/linuxkit/cache"
	"github.com/stretchr/testify/require"
)

func cliOCIArchiveSource(t *testing.T, architectures ...string) string {
	t.Helper()
	dir := t.TempDir()
	_, err := cachepkg.NewProvider(dir)
	require.NoError(t, err)
	cached, err := layout.FromPath(dir)
	require.NoError(t, err)
	var index v1.ImageIndex = empty.Index
	for _, arch := range architectures {
		image, err := random.Image(128, 1)
		require.NoError(t, err)
		config, err := image.ConfigFile()
		require.NoError(t, err)
		config.OS, config.Architecture = "linux", arch
		image, err = mutate.ConfigFile(image, config)
		require.NoError(t, err)
		index = mutate.AppendManifests(index, mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: arch}}})
	}
	require.NoError(t, cached.AppendIndex(index, layout.WithAnnotations(map[string]string{"org.opencontainers.image.ref.name": "example.test/kernel:candidate"})))
	return dir
}

func runOCIArchiveCLI(t *testing.T, input []byte, args ...string) ([]byte, error) {
	t.Helper()
	cmd := newCmd()
	var output bytes.Buffer
	cmd.SetOut(&output)
	cmd.SetErr(&output)
	cmd.SetIn(bytes.NewReader(input))
	cmd.SetArgs(args)
	err := cmd.Execute()
	return output.Bytes(), err
}

func TestCacheOCIArchiveCLIExportInspectImport(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	dir := t.TempDir()
	exported := filepath.Join(dir, "images.tar")
	// Replacing a longer old file must not leave trailing bytes.
	require.NoError(t, os.WriteFile(exported, make([]byte, 1<<20), 0600))
	output, err := runOCIArchiveCLI(t, nil, "--cache", cliOCIArchiveSource(t, "amd64", "arm64", "riscv64"), "cache", "export",
		"--outfile", exported, "example.test/kernel:candidate")
	require.NoError(t, err, "%s", output)
	info, err := os.Stat(exported)
	require.NoError(t, err)
	require.Less(t, info.Size(), int64(1<<20))
	output, err = runOCIArchiveCLI(t, nil, "oci", "inspect", exported)
	require.NoError(t, err, "%s", output)
	var inspection cachepkg.ArchiveInspection
	require.NoError(t, json.Unmarshal(output, &inspection))
	require.Len(t, inspection.Images, 1)
	require.Len(t, inspection.Images[0].Platforms, 3)
	target := filepath.Join(dir, "import-cache")
	output, err = runOCIArchiveCLI(t, nil, "--cache", target, "cache", "import", exported)
	require.NoError(t, err, "%s", output)
	archive, err := runOCIArchiveCLI(t, nil, "--cache", target, "cache", "export", "--outfile", "-", "example.test/kernel:candidate")
	require.NoError(t, err)
	output, err = runOCIArchiveCLI(t, archive, "oci", "inspect", "-")
	require.NoError(t, err, "%s", output)
	var reloaded cachepkg.ArchiveInspection
	require.NoError(t, json.Unmarshal(output, &reloaded))
	require.Equal(t, inspection, reloaded)
	// The default retains all three platforms; an explicit platform exports only
	// that image, retaining its actual manifest type and digest.
	selected, err := runOCIArchiveCLI(t, nil, "--cache", target, "cache", "export", "--platform", "linux/arm64", "--outfile", "-", "example.test/kernel:candidate")
	require.NoError(t, err)
	image, err := cachepkg.ReadOCIArchive(bytes.NewReader(selected))
	require.NoError(t, err)
	defer func() { require.NoError(t, image.Close()) }()
	require.Len(t, image.Inspection().Images[0].Platforms, 1)
	require.Equal(t, "arm64", image.Inspection().Images[0].Platforms[0].Platform.Architecture)
	require.Equal(t, types.DockerManifestSchema2, image.Inspection().Images[0].Descriptor.MediaType)
	// A partially populated cache can still export an explicitly selected platform.
	for _, platform := range inspection.Images[0].Platforms {
		if platform.Platform.Architecture != "amd64" {
			continue
		}
		cached, err := layout.FromPath(target)
		require.NoError(t, err)
		root, err := cached.ImageIndex()
		require.NoError(t, err)
		index, err := root.ImageIndex(inspection.Images[0].Descriptor.Digest)
		require.NoError(t, err)
		unused, err := index.Image(platform.Descriptor.Digest)
		require.NoError(t, err)
		manifest, err := unused.Manifest()
		require.NoError(t, err)
		require.NoError(t, os.Remove(filepath.Join(target, "blobs", "sha256", manifest.Layers[0].Digest.Hex)))
	}
	_, err = runOCIArchiveCLI(t, nil, "--cache", target, "cache", "export", "--outfile", "-", "example.test/kernel:candidate")
	require.Error(t, err, "complete export must fail on missing platform content")
	_, err = runOCIArchiveCLI(t, nil, "--cache", target, "cache", "export", "--platform", "linux/arm64", "--outfile", "-", "example.test/kernel:candidate")
	require.NoError(t, err, "selection must not require unselected layers")
}

func TestCacheOCIArchiveCLIRequiresNamedImages(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	source := cliOCIArchiveSource(t, "amd64")
	cached, err := layout.FromPath(source)
	require.NoError(t, err)
	index, err := cached.ImageIndex()
	require.NoError(t, err)
	roots, err := index.IndexManifest()
	require.NoError(t, err)
	alias := *roots.Manifests[0].DeepCopy()
	alias.Annotations["org.opencontainers.image.ref.name"] = "example.test/other:tag"
	require.NoError(t, cached.AppendDescriptor(alias))
	output, err := runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--outfile", "-", "example.test/kernel:candidate")
	require.NoError(t, err)
	archive, err := cachepkg.ReadOCIArchive(bytes.NewReader(output))
	require.NoError(t, err)
	defer func() { require.NoError(t, archive.Close()) }()
	require.Len(t, archive.Inspection().Images, 1, "unselected cache references must not be exported")
	_, err = runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--outfile", "-")
	require.Error(t, err, "no implicit whole-cache export")
	output, err = runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--outfile", "-", "example.test/kernel:candidate", "example.test/other:tag")
	require.NoError(t, err)
	all, err := cachepkg.ReadOCIArchive(bytes.NewReader(output))
	require.NoError(t, err)
	defer func() { require.NoError(t, all.Close()) }()
	require.Len(t, all.Inspection().Images, 2)
	_, err = runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--platform", "", "--outfile", "-", "example.test/kernel:candidate")
	require.ErrorContains(t, err, "--platform must specify")
	_, err = runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--platform", "linux/arm64", "--outfile", "-", "example.test/kernel:candidate")
	require.ErrorContains(t, err, "found 0")
}

func TestCacheOCIArchiveCLINameAndOtherFormats(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	source := cliOCIArchiveSource(t, "arm64")
	output, err := runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--platform", "linux/arm64",
		"--name", "example.test/renamed:tag", "--outfile", "-", "example.test/kernel:candidate")
	require.NoError(t, err)
	archive, err := cachepkg.ReadOCIArchive(bytes.NewReader(output))
	require.NoError(t, err)
	defer func() { require.NoError(t, archive.Close()) }()
	image := archive.Inspection().Images[0]
	require.Equal(t, "example.test/renamed:tag", image.Reference)
	otherArch := "arm64"
	if runtime.GOARCH == otherArch {
		otherArch = "amd64"
	}
	nativeSource := cliOCIArchiveSource(t, otherArch, runtime.GOARCH)
	for _, format := range []string{"docker", "filesystem"} {
		// Existing callers omit --platform for single-platform output formats.
		// Preserve that behavior and verify they receive a usable native archive.
		native, err := runOCIArchiveCLI(t, nil, "--cache", nativeSource, "cache", "export", "--format", format,
			"--outfile", "-", "example.test/kernel:candidate")
		require.NoError(t, err)
		explicit, err := runOCIArchiveCLI(t, nil, "--cache", nativeSource, "cache", "export", "--format", format,
			"--platform", "linux/"+runtime.GOARCH, "--outfile", "-", "example.test/kernel:candidate")
		require.NoError(t, err)
		require.Equal(t, explicit, native)
		_, err = tar.NewReader(bytes.NewReader(native)).Next()
		require.NoError(t, err)
		output, err := runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--format", format,
			"--platform", "linux/arm64", "--outfile", "-", "example.test/kernel:candidate")
		require.NoError(t, err)
		require.NotEmpty(t, output)
	}
	cmd := cacheCmd()
	for _, child := range cmd.Commands() {
		require.NotEqual(t, "bundle", child.Name())
	}
}

func TestCacheOCIArchiveCLIAnnotations(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	source := cliOCIArchiveSource(t, "arm64")
	dir := t.TempDir()
	first := filepath.Join(dir, "first.tar")
	output, err := runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--outfile", first,
		"--annotation", "com.example.producer=first", "--annotation", `com.example.json={"a":"x,y=z"}`,
		"--annotation", "com.example.empty=", "example.test/kernel:candidate")
	require.NoError(t, err, "%s", output)
	output, err = runOCIArchiveCLI(t, nil, "oci", "inspect", first)
	require.NoError(t, err)
	var inspection cachepkg.ArchiveInspection
	require.NoError(t, json.Unmarshal(output, &inspection))
	require.Equal(t, map[string]string{"com.example.producer": "first", "com.example.json": `{"a":"x,y=z"}`, "com.example.empty": ""}, inspection.Annotations)
	for _, values := range [][]string{{"missing-equals"}, {"=no-key"}, {"key=one", "key=two"}} {
		args := []string{"--cache", source, "cache", "export", "--outfile", "-"}
		for _, value := range values {
			args = append(args, "--annotation", value)
		}
		args = append(args, "example.test/kernel:candidate")
		_, err := runOCIArchiveCLI(t, nil, args...)
		require.Error(t, err)
	}
	_, err = runOCIArchiveCLI(t, nil, "--cache", source, "cache", "export", "--format", "docker", "--platform", "linux/arm64",
		"--annotation", "key=value", "--outfile", "-", "example.test/kernel:candidate")
	require.ErrorContains(t, err, "--annotation requires --format oci")
}

func TestCacheOCIArchiveCLIFailureDoesNotReplaceOutputOrCreateCache(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	dir := t.TempDir()
	archive := filepath.Join(dir, "existing.tar")
	require.NoError(t, os.WriteFile(archive, []byte("keep existing output"), 0600))
	_, err := runOCIArchiveCLI(t, nil, "--cache", cliOCIArchiveSource(t, "amd64"), "cache", "export",
		"--outfile", archive, "example.test/not-cached:tag")
	require.Error(t, err)
	raw, err := os.ReadFile(archive)
	require.NoError(t, err)
	require.Equal(t, "keep existing output", string(raw))
	target := filepath.Join(dir, "must-not-be-created")
	_, err = runOCIArchiveCLI(t, []byte("invalid archive"), "--cache", target, "cache", "import", "-")
	require.Error(t, err)
	_, err = os.Stat(target)
	require.True(t, os.IsNotExist(err))
}

func TestOCIInspectDoesNotUseCache(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	archive, err := runOCIArchiveCLI(t, nil, "--cache", cliOCIArchiveSource(t, "amd64", "arm64"), "cache", "export",
		"--outfile", "-", "example.test/kernel:candidate")
	require.NoError(t, err)
	// A regular file cannot serve as a cache directory. Inspection must still
	// succeed because it only reads the supplied OCI archive.
	cacheFile := filepath.Join(t.TempDir(), "not-a-cache")
	require.NoError(t, os.WriteFile(cacheFile, []byte("unchanged"), 0600))
	output, err := runOCIArchiveCLI(t, archive, "--cache", cacheFile, "oci", "inspect", "-")
	require.NoError(t, err, "%s", output)
	var inspection cachepkg.ArchiveInspection
	require.NoError(t, json.Unmarshal(output, &inspection))
	require.Len(t, inspection.Images[0].Platforms, 2)
	_, err = runOCIArchiveCLI(t, archive[:len(archive)/2], "--cache", cacheFile, "oci", "inspect", "-")
	require.Error(t, err, "inspection must validate archive completeness")
	contents, err := os.ReadFile(cacheFile)
	require.NoError(t, err)
	require.Equal(t, "unchanged", string(contents))
}
