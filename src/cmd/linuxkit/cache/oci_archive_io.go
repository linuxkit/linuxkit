package cache

import (
	"archive/tar"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"

	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/types"
	imagespec "github.com/opencontainers/image-spec/specs-go/v1"
)

func writeOCIArchive(writer io.Writer, inspection ArchiveInspection, graph *archiveGraph) error {
	sort.Slice(inspection.Images, func(i, j int) bool { return inspection.Images[i].Reference < inspection.Images[j].Reference })
	indexBytes, err := json.Marshal(archiveIndex(inspection))
	if err != nil {
		return err
	}
	if len(indexBytes) > archiveMetadataLimit {
		return fmt.Errorf("archive index exceeds size limit")
	}
	tw := tar.NewWriter(writer)
	write := func(name string, size int64, reader io.Reader) error {
		if err := tw.WriteHeader(&tar.Header{Name: name, Mode: 0644, Size: size, Typeflag: tar.TypeReg}); err != nil {
			return err
		}
		n, err := io.Copy(tw, reader)
		if err != nil {
			return err
		}
		if n != size {
			return fmt.Errorf("short write for %s", name)
		}
		return nil
	}
	for _, entry := range []struct{ name, data string }{
		{"oci-layout", `{"imageLayoutVersion":"1.0.0"}`},
		{"index.json", string(indexBytes)},
	} {
		if err := write(entry.name, int64(len(entry.data)), strings.NewReader(entry.data)); err != nil {
			return err
		}
	}
	keys := make([]string, 0, len(graph.nodes))
	for hash := range graph.nodes {
		keys = append(keys, hash.String())
	}
	sort.Strings(keys)
	for _, key := range keys {
		hash, err := v1.NewHash(key)
		if err != nil {
			return err
		}
		desc := graph.nodes[hash].descriptor
		file, err := os.Open(archiveBlobPath(graph.dir, hash))
		if err != nil {
			return err
		}
		err = write("blobs/sha256/"+hash.Hex, desc.Size, file)
		closeErr := file.Close()
		if err != nil {
			return err
		}
		if closeErr != nil {
			return closeErr
		}
	}
	return tw.Close()
}

// ReadOCIArchive validates the entire archive in a private temporary directory before
// returning it. No files or image references in the cache are changed here.
func ReadOCIArchive(reader io.Reader) (_ *OCIArchive, result error) {
	dir, err := os.MkdirTemp("", "linuxkit-archive-")
	if err != nil {
		return nil, err
	}
	defer func() {
		if result != nil {
			_ = os.RemoveAll(dir)
		}
	}()
	seen := map[string]bool{}
	blobs := map[v1.Hash]int64{}
	tr := tar.NewReader(reader)
	for {
		header, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		filename := strings.TrimSuffix(header.Name, "/")
		if filename == "" || path.IsAbs(filename) || path.Clean(filename) != filename || strings.Contains(filename, "\\") || seen[filename] {
			return nil, fmt.Errorf("unsafe or duplicate archive path %q", header.Name)
		}
		seen[filename] = true
		if header.Typeflag == tar.TypeDir && (filename == "blobs" || filename == "blobs/sha256") {
			continue
		}
		// tar.Reader normalizes the legacy zero regular-file flag to TypeReg.
		if header.Typeflag != tar.TypeReg {
			return nil, fmt.Errorf("archive entries must be regular files: %s", header.Name)
		}
		if header.Name != filename {
			return nil, fmt.Errorf("noncanonical archive path %q", header.Name)
		}
		isMetadata := filename == "oci-layout" || filename == "index.json"
		var hash v1.Hash
		if !isMetadata {
			if !strings.HasPrefix(filename, "blobs/sha256/") {
				return nil, fmt.Errorf("unexpected archive path %q", filename)
			}
			hash = v1.Hash{Algorithm: "sha256", Hex: strings.TrimPrefix(filename, "blobs/sha256/")}
			if err := archiveHash(hash); err != nil {
				return nil, err
			}
		} else if header.Size > archiveMetadataLimit {
			return nil, fmt.Errorf("metadata file %s exceeds size limit", filename)
		}
		filePath := filepath.Join(dir, filepath.FromSlash(filename))
		if err := os.MkdirAll(filepath.Dir(filePath), 0700); err != nil {
			return nil, err
		}
		file, err := os.OpenFile(filePath, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			return nil, err
		}
		n, copyErr := io.Copy(file, tr)
		closeErr := file.Close()
		if copyErr != nil {
			return nil, copyErr
		}
		if closeErr != nil {
			return nil, closeErr
		}
		if n != header.Size {
			return nil, fmt.Errorf("truncated archive entry %s", filename)
		}
		if !isMetadata {
			blobs[hash] = n
		}
	}
	// Only zero padding may follow the TAR end marker, not a second archive.
	padding := make([]byte, 32*1024)
	for {
		n, err := reader.Read(padding)
		for _, value := range padding[:n] {
			if value != 0 {
				return nil, fmt.Errorf("unexpected trailing data after OCI archive")
			}
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
	}
	for _, required := range []string{"oci-layout", "index.json"} {
		if !seen[required] {
			return nil, fmt.Errorf("missing archive file %s", required)
		}
	}
	layoutBytes, err := os.ReadFile(filepath.Join(dir, "oci-layout"))
	if err != nil {
		return nil, err
	}
	var layout struct {
		Version string `json:"imageLayoutVersion"`
	}
	if err := archiveJSON(bytes.NewReader(layoutBytes), &layout); err != nil || layout.Version != "1.0.0" {
		return nil, fmt.Errorf("invalid OCI layout version")
	}
	b := &OCIArchive{dir: dir, graph: newOCIArchiveGraph(dir)}
	indexBytes, err := os.ReadFile(filepath.Join(dir, "index.json"))
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(indexBytes, &b.index); err != nil || b.index.SchemaVersion != 2 ||
		(b.index.MediaType != "" && b.index.MediaType != types.OCIImageIndex) {
		return nil, fmt.Errorf("invalid archive index")
	}
	b.inspection.SchemaVersion = 1
	b.inspection.Annotations = copyArchiveAnnotations(b.index.Annotations)
	if len(b.index.Manifests) == 0 {
		return nil, fmt.Errorf("archive contains no images")
	}
	roots := map[string]v1.Descriptor{}
	for _, desc := range b.index.Manifests {
		ref := desc.Annotations[imagespec.AnnotationRefName]
		if desc.Annotations["io.containerd.image.name"] != "" {
			ref = desc.Annotations["io.containerd.image.name"]
		}
		canonical, err := archiveReference(ref)
		if err != nil || ref == "" {
			return nil, fmt.Errorf("invalid archive reference %q", ref)
		}
		ref = canonical
		if _, exists := roots[ref]; exists {
			return nil, fmt.Errorf("duplicate archive reference %s", ref)
		}
		desc = *desc.DeepCopy()
		desc.Annotations[imagespec.AnnotationRefName] = ref
		image, err := b.graph.image(ref, desc)
		if err != nil {
			return nil, fmt.Errorf("validating %s: %w", ref, err)
		}
		b.inspection.Images = append(b.inspection.Images, image)
		roots[ref] = desc
	}
	if len(blobs) != len(b.graph.nodes) {
		return nil, fmt.Errorf("unreferenced blobs in archive")
	}
	sort.Slice(b.inspection.Images, func(i, j int) bool { return b.inspection.Images[i].Reference < b.inspection.Images[j].Reference })
	return b, nil
}

func atomicOCIArchiveFile(filename string, writer func(io.Writer) error) error {
	file, err := os.CreateTemp(filepath.Dir(filename), ".linuxkit-archive-*")
	if err != nil {
		return err
	}
	defer func() { _ = os.Remove(file.Name()) }()
	if err := writer(file); err != nil {
		_ = file.Close()
		return err
	}
	if err := file.Sync(); err != nil {
		_ = file.Close()
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	return os.Rename(file.Name(), filename)
}

// ImportOCI checks reference conflicts before installing blobs and commits the
// cache index in one rename. Different content needs explicit replacement; this
// operation replaces references rather than combining architecture outputs.
func (p *Provider) ImportOCI(b *OCIArchive, replace bool) error {
	if err := p.Lock(); err != nil {
		return err
	}
	defer p.Unlock()
	index, err := p.cache.ImageIndex()
	if err != nil {
		return err
	}
	current, err := index.IndexManifest()
	if err != nil {
		return err
	}
	incoming := map[string]v1.Descriptor{}
	for _, image := range b.inspection.Images {
		incoming[image.Reference] = image.Descriptor
	}
	var kept []v1.Descriptor
	for _, desc := range current.Manifests {
		ref, _ := archiveReference(desc.Annotations[imagespec.AnnotationRefName])
		if update, exists := incoming[ref]; exists {
			if update.Digest != desc.Digest && !replace {
				return fmt.Errorf("cache reference %s already has different content; use --replace to replace it", ref)
			}
			continue
		}
		kept = append(kept, desc)
	}
	for hash, node := range b.graph.nodes {
		destination := archiveBlobPath(p.dir, hash)
		if err := checkOCIArchiveBlob(destination, node.descriptor); err == nil {
			continue
		}
		if err := os.MkdirAll(filepath.Dir(destination), 0755); err != nil {
			return err
		}
		err := atomicOCIArchiveFile(destination, func(writer io.Writer) error {
			file, err := os.Open(archiveBlobPath(b.dir, hash))
			if err != nil {
				return err
			}
			defer func() { _ = file.Close() }()
			_, err = io.Copy(writer, file)
			return err
		})
		if err != nil {
			return err
		}
	}
	for _, image := range b.inspection.Images {
		kept = append(kept, image.Descriptor)
	}
	current.Manifests = kept
	return atomicOCIArchiveFile(filepath.Join(p.dir, "index.json"), func(writer io.Writer) error {
		return json.NewEncoder(writer).Encode(current)
	})
}
