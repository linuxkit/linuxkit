package cache

import (
	"archive/tar"
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/types"
	"github.com/stretchr/testify/require"
)

const archiveTestRef = "example.test/kernel:candidate"

func TestOCIArchiveReferenceNormalization(t *testing.T) {
	for input, expected := range map[string]string{
		"alpine":                    "docker.io/library/alpine:latest",
		"linuxkit/kernel:candidate": "docker.io/linuxkit/kernel:candidate",
		"index.docker.io/linuxkit/kernel:candidate":     "docker.io/linuxkit/kernel:candidate",
		"localhost:5000/linuxkit/kernel:candidate":      "localhost:5000/linuxkit/kernel:candidate",
		"example.test/index.docker.io/kernel:candidate": "example.test/index.docker.io/kernel:candidate",
	} {
		actual, err := archiveReference(input)
		require.NoError(t, err)
		require.Equal(t, expected, actual)
	}
}

func archiveTestProvider(t *testing.T, arch string, asIndex bool) *Provider {
	t.Helper()
	p, err := NewProvider(t.TempDir())
	require.NoError(t, err)
	image, err := random.Image(256, 1)
	require.NoError(t, err)
	config, err := image.ConfigFile()
	require.NoError(t, err)
	config.OS, config.Architecture = "linux", arch
	config.Config.Labels = map[string]string{
		"org.mobyproject.linuxkit.kernel.buildimage": "linuxkit/gcc:pinned",
		"org.opencontainers.image.revision":          "physical-build-" + arch,
	}
	image, err = mutate.ConfigFile(image, config)
	require.NoError(t, err)
	annotation := layout.WithAnnotations(map[string]string{"org.opencontainers.image.ref.name": archiveTestRef})
	if asIndex {
		index := mutate.AppendManifests(empty.Index, mutate.IndexAddendum{
			Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: arch},
				Annotations: map[string]string{"test": "preserved"}},
		})
		require.NoError(t, p.cache.AppendIndex(index, annotation))
	} else {
		require.NoError(t, p.cache.AppendImage(image, annotation))
	}
	return p
}

func exportTestOCIArchive(t *testing.T, p *Provider, refs []string) []byte {
	t.Helper()
	var archive bytes.Buffer
	require.NoError(t, p.ExportOCI(&archive, refs))
	return archive.Bytes()
}

func readTestOCIArchive(t *testing.T, archive []byte) *OCIArchive {
	t.Helper()
	b, err := ReadOCIArchive(bytes.NewReader(archive))
	require.NoError(t, err)
	t.Cleanup(func() { require.NoError(t, b.Close()) })
	return b
}

func TestOCIArchiveLosslessRoundTrip(t *testing.T) {
	for _, asIndex := range []bool{false, true} {
		t.Run(map[bool]string{false: "image", true: "index"}[asIndex], func(t *testing.T) {
			p := archiveTestProvider(t, "arm64", asIndex)
			archive := exportTestOCIArchive(t, p, []string{archiveTestRef})
			b := readTestOCIArchive(t, archive)
			image := b.Inspection().Images[0]
			if asIndex {
				require.Equal(t, types.OCIImageIndex, image.Descriptor.MediaType)
			} else {
				require.Equal(t, types.DockerManifestSchema2, image.Descriptor.MediaType)
			}
			require.Equal(t, "arm64", image.Platforms[0].Platform.Architecture)
			require.Equal(t, "linuxkit/gcc:pinned", image.Platforms[0].Labels["org.mobyproject.linuxkit.kernel.buildimage"])
			require.Equal(t, "physical-build-arm64", image.Platforms[0].Labels["org.opencontainers.image.revision"])
			target, err := NewProvider(t.TempDir())
			require.NoError(t, err)
			require.NoError(t, target.ImportOCI(b, false))
			require.NoError(t, target.ImportOCI(b, false), "identical imports are idempotent")
			again := exportTestOCIArchive(t, target, []string{archiveTestRef})
			require.Equal(t, archive, again, "full descriptors, media types, and all blob bytes survive import")
			if asIndex {
				require.Equal(t, "preserved", image.Platforms[0].Descriptor.Annotations["test"])
			}
		})
	}
}

func TestOCIArchiveOuterAnnotations(t *testing.T) {
	p := archiveTestProvider(t, "arm64", true)
	plain := readTestOCIArchive(t, exportTestOCIArchive(t, p, []string{archiveTestRef}))
	annotations := map[string]string{"com.example.note": "a,b=c", "com.example.empty": ""}
	var output bytes.Buffer
	require.NoError(t, p.ExportOCIWithOptions(&output, []string{archiveTestRef}, ArchiveExportOptions{Annotations: annotations}))
	annotated := readTestOCIArchive(t, output.Bytes())
	require.Equal(t, annotations, annotated.Inspection().Annotations)
	require.Equal(t, plain.Inspection().Images, annotated.Inspection().Images, "outer annotations must not change image descriptors or digests")
	require.Len(t, annotated.graph.nodes, len(plain.graph.nodes))
	for hash := range plain.graph.nodes {
		original, err := os.ReadFile(archiveBlobPath(plain.dir, hash))
		require.NoError(t, err)
		actual, err := os.ReadFile(archiveBlobPath(annotated.dir, hash))
		require.NoError(t, err)
		require.Equal(t, original, actual, "annotations must not change any image blob")
	}
	copy := annotated.Inspection()
	copy.Annotations["com.example.note"] = "changed"
	require.Equal(t, "a,b=c", annotated.Inspection().Annotations["com.example.note"])
}

func TestOCIArchiveNestedIndexesAttestationsAndAliases(t *testing.T) {
	f := newPushFixture(t)
	alias := "example.test/kernel:alias"
	require.NoError(t, f.p.DescriptorWrite(alias, f.root))
	refs := []string{"example.test/kernel:test", alias}
	archive := exportTestOCIArchive(t, f.p, refs)
	b := readTestOCIArchive(t, archive)
	require.Len(t, b.Inspection().Images, 2)
	require.Len(t, b.Inspection().Images[0].Platforms, 1)
	for _, desc := range []v1.Descriptor{f.root, f.nested, f.attestation, f.attestationConfig, f.attestationLayer} {
		require.Contains(t, b.graph.nodes, desc.Digest)
	}
	tr := tar.NewReader(bytes.NewReader(archive))
	seen := map[string]bool{}
	for {
		h, err := tr.Next()
		if err == io.EOF {
			break
		}
		require.NoError(t, err)
		require.False(t, seen[h.Name], "shared blobs occur exactly once")
		require.True(t, h.Name == "oci-layout" || h.Name == "index.json" || strings.HasPrefix(h.Name, "blobs/sha256/"),
			"exports contain only standard OCI-layout files, got %s", h.Name)
		seen[h.Name] = true
	}
	require.Equal(t, archive, exportTestOCIArchive(t, f.p, []string{alias, refs[0]}))
}

func TestOCIArchiveReadsStandardLayout(t *testing.T) {
	p := archiveTestProvider(t, "arm64", true)
	// Build an OCI-layout tar directly from the cache files, as an independent
	// producer would. Use BuildKit's name annotation.
	indexBytes, err := os.ReadFile(filepath.Join(p.dir, "index.json"))
	require.NoError(t, err)
	var index v1.IndexManifest
	require.NoError(t, json.Unmarshal(indexBytes, &index))
	original := index.Manifests[0].Digest
	index.Manifests[0].Annotations = map[string]string{
		"io.containerd.image.name":          "linuxkit/example:test",
		"org.opencontainers.image.ref.name": "test",
	}
	indexBytes, err = json.Marshal(index)
	require.NoError(t, err)
	var output bytes.Buffer
	tw := tar.NewWriter(&output)
	require.NoError(t, filepath.WalkDir(p.dir, func(filename string, entry os.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		relative, err := filepath.Rel(p.dir, filename)
		require.NoError(t, err)
		relative = filepath.ToSlash(relative)
		if relative != "oci-layout" && relative != "index.json" && !strings.HasPrefix(relative, "blobs/sha256/") {
			return nil
		}
		raw, err := os.ReadFile(filename)
		require.NoError(t, err)
		if relative == "index.json" {
			raw = indexBytes
		}
		require.NoError(t, tw.WriteHeader(&tar.Header{Name: relative, Mode: 0644, Typeflag: tar.TypeReg, Size: int64(len(raw))}))
		_, err = tw.Write(raw)
		return err
	}))
	require.NoError(t, tw.Close())
	archive := readTestOCIArchive(t, output.Bytes())
	image := archive.Inspection().Images[0]
	require.Equal(t, "docker.io/linuxkit/example:test", image.Reference)
	require.Equal(t, original, image.Descriptor.Digest)
	target, err := NewProvider(t.TempDir())
	require.NoError(t, err)
	require.NoError(t, target.ImportOCI(archive, false))
	roundTrip := readTestOCIArchive(t, exportTestOCIArchive(t, target, []string{image.Reference}))
	require.Equal(t, original, roundTrip.Inspection().Images[0].Descriptor.Digest)
}

func TestOCIArchiveImportKeepsOtherReferencesAndRepairsCorruptBlobs(t *testing.T) {
	p := archiveTestProvider(t, "arm64", true)
	b := readTestOCIArchive(t, exportTestOCIArchive(t, p, []string{archiveTestRef}))
	alias := "example.test/kernel:keep"
	require.NoError(t, p.DescriptorWrite(alias, b.Inspection().Images[0].Descriptor))
	// Installing a validated archive repairs a damaged immutable blob as well as
	// restoring an absent one, without changing unrelated named references.
	for hash := range b.graph.nodes {
		require.NoError(t, os.WriteFile(archiveBlobPath(p.dir, hash), []byte("corrupt"), 0600))
		break
	}
	require.NoError(t, p.ImportOCI(b, false))
	result := readTestOCIArchive(t, exportTestOCIArchive(t, p, []string{archiveTestRef, alias}))
	require.Len(t, result.Inspection().Images, 2)
	copy := b.Inspection()
	copy.Images[0].Descriptor.Annotations["mutated"] = "yes"
	copy.Images[0].Platforms[0].Platform.Architecture = "wrong"
	copy.Images[0].Platforms[0].Labels["org.opencontainers.image.revision"] = "wrong"
	require.NotContains(t, b.Inspection().Images[0].Descriptor.Annotations, "mutated")
	require.Equal(t, "arm64", b.Inspection().Images[0].Platforms[0].Platform.Architecture)
	require.Equal(t, "physical-build-arm64", b.Inspection().Images[0].Platforms[0].Labels["org.opencontainers.image.revision"])
}

func TestOCIArchiveImportRejectsConflictingReference(t *testing.T) {
	target := archiveTestProvider(t, "arm64", true)
	incoming := readTestOCIArchive(t, exportTestOCIArchive(t, archiveTestProvider(t, "amd64", true), []string{archiveTestRef}))
	indexPath := filepath.Join(target.dir, "index.json")
	before, err := os.ReadFile(indexPath)
	require.NoError(t, err)
	require.ErrorContains(t, target.ImportOCI(incoming, false), "different content")
	after, err := os.ReadFile(indexPath)
	require.NoError(t, err)
	require.Equal(t, before, after, "conflicting imports must not change cache references")
	require.NoError(t, target.ImportOCI(incoming, true))
	replaced := readTestOCIArchive(t, exportTestOCIArchive(t, target, []string{archiveTestRef}))
	require.Equal(t, incoming.Inspection().Images, replaced.Inspection().Images)
}

func rewriteTestOCIArchive(t *testing.T, archive []byte, change func(*tar.Header, []byte) (*tar.Header, []byte)) []byte {
	t.Helper()
	var result bytes.Buffer
	tw := tar.NewWriter(&result)
	tr := tar.NewReader(bytes.NewReader(archive))
	for {
		header, err := tr.Next()
		if err == io.EOF {
			break
		}
		require.NoError(t, err)
		data, err := io.ReadAll(tr)
		require.NoError(t, err)
		header, data = change(header, data)
		if header == nil {
			continue
		}
		header.Size = int64(len(data))
		require.NoError(t, tw.WriteHeader(header))
		_, err = tw.Write(data)
		require.NoError(t, err)
	}
	require.NoError(t, tw.Close())
	return result.Bytes()
}

func TestOCIArchiveRejectsInvalidArchiveBeforeImport(t *testing.T) {
	p := archiveTestProvider(t, "amd64", true)
	archive := exportTestOCIArchive(t, p, []string{archiveTestRef})
	for _, name := range []string{"corrupt-blob", "missing-blob", "wrong-index-type", "traversal", "symlink", "hardlink", "unexpected-file", "inline-data"} {
		t.Run(name, func(t *testing.T) {
			changed := false
			bad := rewriteTestOCIArchive(t, archive, func(h *tar.Header, data []byte) (*tar.Header, []byte) {
				if strings.HasPrefix(h.Name, "blobs/") && !changed {
					switch name {
					case "corrupt-blob":
						data[0] ^= 1
					case "missing-blob":
						changed = true
						return nil, nil
					case "traversal":
						h.Name = "blobs/sha256/../../escaped"
					case "symlink":
						h.Typeflag, h.Linkname, data = tar.TypeSymlink, "/tmp/escaped", nil
					case "hardlink":
						h.Typeflag, h.Linkname, data = tar.TypeLink, "index.json", nil
					case "unexpected-file":
						h.Name = "credentials.json"
					}
					changed = true
				}
				if name == "wrong-index-type" && h.Name == "index.json" {
					var index v1.IndexManifest
					require.NoError(t, json.Unmarshal(data, &index))
					index.MediaType = types.OCIManifestSchema1
					data, _ = json.Marshal(index)
				}
				if name == "inline-data" && h.Name == "index.json" {
					var index v1.IndexManifest
					require.NoError(t, json.Unmarshal(data, &index))
					index.Manifests[0].Data = []byte("wrong inline content")
					data, _ = json.Marshal(index)
				}
				return h, data
			})
			b, err := ReadOCIArchive(bytes.NewReader(bad))
			require.Error(t, err)
			require.Nil(t, b)
		})
	}
	_, err := ReadOCIArchive(bytes.NewReader(archive[:len(archive)/2]))
	require.Error(t, err)
	_, err = ReadOCIArchive(bytes.NewReader(append(archive, []byte("trailing nonzero data")...)))
	require.ErrorContains(t, err, "trailing data")
	var duplicate bytes.Buffer
	tw := tar.NewWriter(&duplicate)
	for i := 0; i < 2; i++ {
		require.NoError(t, tw.WriteHeader(&tar.Header{Name: "oci-layout", Mode: 0600, Typeflag: tar.TypeReg}))
	}
	require.NoError(t, tw.Close())
	_, err = ReadOCIArchive(bytes.NewReader(duplicate.Bytes()))
	require.ErrorContains(t, err, "duplicate archive path")
}

func TestOCIArchiveExportFailsClosedOnMissingContent(t *testing.T) {
	f := newPushFixture(t)
	require.NoError(t, os.Remove(f.path(f.layer)))
	var output bytes.Buffer
	require.Error(t, f.p.ExportOCI(&output, []string{"example.test/kernel:test"}))
	require.Empty(t, output.Bytes())
	p := archiveTestProvider(t, "arm64", true)
	require.ErrorContains(t, p.ExportOCI(io.Discard, []string{"example.test/missing:tag"}), "not in the local cache")
}
