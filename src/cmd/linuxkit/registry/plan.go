package registry

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/remote/transport"
)

// PlatformAvailability records a runtime manifest, not an attestation. A missing
// platform is different from an unsuccessful or incomplete registry lookup.
type PlatformAvailability struct {
	Platform       v1.Platform `json:"platform"`
	Exists         bool        `json:"exists"`
	ManifestDigest string      `json:"manifest_digest,omitempty"`
}

type ImageAvailability struct {
	Reference  string                 `json:"reference"`
	RootDigest string                 `json:"root_digest,omitempty"`
	Platforms  []PlatformAvailability `json:"platforms"`
}

// ResolvePlatforms checks the published image graph using manifests and configs
// only. It never reads layers, a local image cache, Docker, or BuildKit. Only a
// 404 on the requested root manifest is absence; authentication, transport, and
// missing referenced metadata errors must not authorize expensive compilation.
func ResolvePlatforms(ctx context.Context, ref name.Reference, platforms []v1.Platform, options ...remote.Option) (ImageAvailability, error) {
	result := ImageAvailability{Reference: ref.Name(), Platforms: []PlatformAvailability{}}
	for _, platform := range platforms {
		if platform.OS == "" || platform.Architecture == "" {
			return result, fmt.Errorf("platform must include OS and architecture")
		}
		result.Platforms = append(result.Platforms, PlatformAvailability{Platform: platform})
	}
	if len(platforms) == 0 {
		return result, fmt.Errorf("at least one platform is required")
	}
	options = append(options, remote.WithContext(ctx))
	desc, err := GetRemote().Get(ref, options...)
	if err != nil {
		var response *transport.Error
		if ctx.Err() == nil && errors.As(err, &response) && response.StatusCode == http.StatusNotFound &&
			response.Request != nil && strings.Contains(response.Request.URL.Path, "/manifests/") {
			return result, nil
		}
		return result, fmt.Errorf("looking up %s: %w", ref.Name(), err)
	}
	result.RootDigest = desc.Digest.String()

	readImage := func(image v1.Image, descriptor v1.Descriptor) error {
		manifest, err := image.Manifest()
		if err != nil {
			return err
		}
		if manifest.SchemaVersion != 2 || (manifest.MediaType != "" && manifest.MediaType != descriptor.MediaType) {
			return fmt.Errorf("invalid image manifest metadata for %s", descriptor.Digest)
		}
		config, err := image.ConfigFile()
		if err != nil {
			return fmt.Errorf("reading config for %s: %w", descriptor.Digest, err)
		}
		if config.OS == "unknown" && config.Architecture == "unknown" {
			return nil
		}
		actual := config.Platform()
		if actual == nil || actual.OS == "" || actual.Architecture == "" {
			return fmt.Errorf("missing runtime platform for %s", descriptor.Digest)
		}
		if stated := descriptor.Platform; stated != nil {
			if stated.OS != actual.OS || stated.Architecture != actual.Architecture ||
				(stated.Variant != "" && actual.Variant != "" && stated.Variant != actual.Variant) {
				return fmt.Errorf("descriptor/config platform mismatch for %s", descriptor.Digest)
			}
			actual = stated.DeepCopy()
			if actual.Variant == "" {
				actual.Variant = config.Variant
			}
		}
		for i := range result.Platforms {
			entry := &result.Platforms[i]
			if !actual.Satisfies(entry.Platform) {
				continue
			}
			if entry.Exists && entry.ManifestDigest != descriptor.Digest.String() {
				return fmt.Errorf("multiple runtime manifests match %s in %s; specify a variant", entry.Platform.String(), ref.Name())
			}
			entry.Exists, entry.ManifestDigest = true, descriptor.Digest.String()
		}
		return nil
	}

	active := map[v1.Hash]bool{}
	visited := map[v1.Hash]bool{}
	var walk func(v1.ImageIndex, int) error
	walk = func(index v1.ImageIndex, depth int) error {
		if depth > 64 {
			return fmt.Errorf("excessively nested image index")
		}
		manifest, err := index.IndexManifest()
		if err != nil {
			return err
		}
		mediaType, err := index.MediaType()
		if err != nil {
			return err
		}
		if manifest.SchemaVersion != 2 || (manifest.MediaType != "" && manifest.MediaType != mediaType) {
			return fmt.Errorf("invalid image index metadata")
		}
		for _, child := range manifest.Manifests {
			if child.Annotations["vnd.docker.reference.type"] == "attestation-manifest" ||
				(child.Platform != nil && child.Platform.OS == "unknown" && child.Platform.Architecture == "unknown") {
				continue
			}
			if active[child.Digest] {
				return fmt.Errorf("image index cycle at %s", child.Digest)
			}
			if child.MediaType.IsIndex() {
				if visited[child.Digest] {
					continue
				}
				nested, err := index.ImageIndex(child.Digest)
				if err != nil {
					return err
				}
				visited[child.Digest] = true
				active[child.Digest] = true
				err = walk(nested, depth+1)
				delete(active, child.Digest)
				if err != nil {
					return err
				}
			} else if child.MediaType.IsImage() {
				image, err := index.Image(child.Digest)
				if err != nil {
					return err
				}
				if err := readImage(image, child); err != nil {
					return err
				}
			}
		}
		return nil
	}
	if desc.MediaType.IsIndex() {
		index, err := desc.ImageIndex()
		if err != nil {
			return result, err
		}
		active[desc.Digest] = true
		if err := walk(index, 0); err != nil {
			return result, fmt.Errorf("reading platform metadata for %s: %w", ref.Name(), err)
		}
	} else if desc.MediaType.IsImage() {
		image, err := desc.Image()
		if err != nil {
			return result, err
		}
		if err := readImage(image, desc.Descriptor); err != nil {
			return result, err
		}
	} else {
		return result, fmt.Errorf("unsupported root media type %s for %s", desc.MediaType, ref.Name())
	}
	return result, nil
}
