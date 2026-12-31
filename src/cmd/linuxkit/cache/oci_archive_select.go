package cache

import (
	"encoding/json"
	"fmt"
	"os"

	v1 "github.com/google/go-containerregistry/pkg/v1"
)

// Selection reads index/config metadata only. Blobs for unselected platforms
// need not be cached; the chosen image's complete closure is validated by export.
func selectArchivePlatform(dir string, root v1.Descriptor, platform v1.Platform) (v1.Descriptor, error) {
	if platform.OS == "" || platform.Architecture == "" {
		return v1.Descriptor{}, fmt.Errorf("platform must include OS and architecture")
	}
	readJSON := func(desc v1.Descriptor, target interface{}) error {
		if desc.Size > archiveMetadataLimit {
			return fmt.Errorf("metadata exceeds size limit for %s", desc.Digest)
		}
		filename := archiveBlobPath(dir, desc.Digest)
		if err := checkOCIArchiveBlob(filename, desc); err != nil {
			return err
		}
		raw, err := os.ReadFile(filename)
		if err != nil {
			return err
		}
		return json.Unmarshal(raw, target)
	}
	found := map[v1.Hash]v1.Descriptor{}
	active := map[v1.Hash]bool{}
	var walk func(v1.Descriptor, int) error
	walk = func(desc v1.Descriptor, depth int) error {
		if desc.Platform != nil {
			p := desc.Platform
			if (p.OS != "" && p.OS != platform.OS) || (p.Architecture != "" && p.Architecture != platform.Architecture) ||
				(platform.Variant != "" && p.Variant != "" && p.Variant != platform.Variant) {
				return nil
			}
		}
		if active[desc.Digest] || depth > 64 {
			return fmt.Errorf("cyclic or excessively nested index at %s", desc.Digest)
		}
		active[desc.Digest] = true
		defer delete(active, desc.Digest)
		if desc.MediaType.IsIndex() {
			var index v1.IndexManifest
			if err := readJSON(desc, &index); err != nil {
				return err
			}
			if index.SchemaVersion != 2 || (index.MediaType != "" && index.MediaType != desc.MediaType) {
				return fmt.Errorf("invalid index %s", desc.Digest)
			}
			for _, child := range index.Manifests {
				if err := walk(child, depth+1); err != nil {
					return err
				}
			}
			return nil
		}
		if !desc.MediaType.IsImage() {
			return fmt.Errorf("unsupported image media type %s", desc.MediaType)
		}
		if desc.Annotations["vnd.docker.reference.type"] == "attestation-manifest" {
			return nil
		}
		var manifest v1.Manifest
		if err := readJSON(desc, &manifest); err != nil {
			return err
		}
		if manifest.SchemaVersion != 2 || (manifest.MediaType != "" && manifest.MediaType != desc.MediaType) {
			return fmt.Errorf("invalid image manifest %s", desc.Digest)
		}
		var config v1.ConfigFile
		if err := readJSON(manifest.Config, &config); err != nil {
			return err
		}
		actual := config.Platform()
		if actual != nil && desc.Platform != nil {
			if actual.OS != desc.Platform.OS || actual.Architecture != desc.Platform.Architecture ||
				(actual.Variant != "" && desc.Platform.Variant != "" && actual.Variant != desc.Platform.Variant) {
				return fmt.Errorf("platform descriptor/configuration mismatch for %s", desc.Digest)
			}
			actual = desc.Platform
		}
		if actual != nil && actual.Satisfies(platform) {
			found[desc.Digest] = *desc.DeepCopy()
		}
		return nil
	}
	if err := walk(root, 0); err != nil {
		return v1.Descriptor{}, err
	}
	if len(found) != 1 {
		return v1.Descriptor{}, fmt.Errorf("expected one image for platform %s, found %d; specify a variant if needed", platform.String(), len(found))
	}
	for _, desc := range found {
		return desc, nil
	}
	panic("unreachable")
}
