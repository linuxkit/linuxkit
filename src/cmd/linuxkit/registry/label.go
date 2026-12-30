package registry

import (
	"fmt"
	"strings"

	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/remote"
)

// ImageLabel reads one common, nonempty configuration label from every platform
// image. It fetches metadata only and ignores BuildKit attestation manifests.
func ImageLabel(desc *remote.Descriptor, label string) (string, error) {
	var value string
	read := func(image v1.Image) error {
		config, err := image.ConfigFile()
		if err != nil {
			return fmt.Errorf("reading image configuration: %w", err)
		}
		candidate := strings.TrimSpace(config.Config.Labels[label])
		if candidate == "" {
			return fmt.Errorf("missing label %q on %s/%s image", label, config.OS, config.Architecture)
		}
		if value != "" && value != candidate {
			return fmt.Errorf("inconsistent label %q across platform images: %q != %q", label, value, candidate)
		}
		value = candidate
		return nil
	}
	seen := map[v1.Hash]bool{}
	var walk func(v1.ImageIndex) error
	walk = func(index v1.ImageIndex) error {
		manifest, err := index.IndexManifest()
		if err != nil {
			return err
		}
		for _, child := range manifest.Manifests {
			if child.Annotations["vnd.docker.reference.type"] == "attestation-manifest" ||
				(child.Platform != nil && child.Platform.OS == "unknown" && child.Platform.Architecture == "unknown") {
				continue
			}
			if seen[child.Digest] {
				continue
			}
			seen[child.Digest] = true
			if child.MediaType.IsIndex() {
				nested, err := index.ImageIndex(child.Digest)
				if err != nil {
					return err
				}
				if err := walk(nested); err != nil {
					return err
				}
			} else {
				image, err := index.Image(child.Digest)
				if err != nil {
					return err
				}
				if err := read(image); err != nil {
					return err
				}
			}
		}
		return nil
	}
	if desc.MediaType.IsIndex() {
		index, err := desc.ImageIndex()
		if err != nil {
			return "", err
		}
		if err := walk(index); err != nil {
			return "", err
		}
	} else {
		image, err := desc.Image()
		if err != nil {
			return "", err
		}
		if err := read(image); err != nil {
			return "", err
		}
	}
	if value == "" {
		return "", fmt.Errorf("no platform images containing label %q", label)
	}
	return value, nil
}
