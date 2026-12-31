package cache

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/types"
	imagespec "github.com/opencontainers/image-spec/specs-go/v1"
)

const archiveMetadataLimit = 16 << 20

// ArchivePlatform describes a runtime image using only its OCI descriptor and config.
type ArchivePlatform struct {
	Platform   v1.Platform       `json:"platform"`
	Descriptor v1.Descriptor     `json:"descriptor"`
	Labels     map[string]string `json:"labels,omitempty"`
}

type ArchiveImage struct {
	Reference  string            `json:"reference"`
	Descriptor v1.Descriptor     `json:"descriptor"`
	Platforms  []ArchivePlatform `json:"platforms"`
}

type ArchiveInspection struct {
	SchemaVersion int               `json:"schema_version"`
	Annotations   map[string]string `json:"annotations,omitempty"`
	Images        []ArchiveImage    `json:"images"`
}

// OCIArchive owns a validated temporary OCI layout. Call Close when finished.
type OCIArchive struct {
	inspection ArchiveInspection
	dir        string
	index      v1.IndexManifest
	graph      *archiveGraph
}

func (b *OCIArchive) Close() error { return os.RemoveAll(b.dir) }

// Inspection returns a copy; callers cannot change the validated import plan.
func (b *OCIArchive) Inspection() ArchiveInspection {
	result := b.inspection
	result.Annotations = copyArchiveAnnotations(result.Annotations)
	result.Images = append([]ArchiveImage(nil), result.Images...)
	for i := range result.Images {
		image := &result.Images[i]
		image.Descriptor = *image.Descriptor.DeepCopy()
		image.Platforms = append([]ArchivePlatform{}, image.Platforms...)
		for j := range image.Platforms {
			platform := &image.Platforms[j]
			platform.Platform = *platform.Platform.DeepCopy()
			platform.Descriptor = *platform.Descriptor.DeepCopy()
			if platform.Labels != nil {
				labels := make(map[string]string, len(platform.Labels))
				for key, value := range platform.Labels {
					labels[key] = value
				}
				platform.Labels = labels
			}
		}
	}
	return result
}

func copyArchiveAnnotations(annotations map[string]string) map[string]string {
	if annotations == nil {
		return nil
	}
	result := make(map[string]string, len(annotations))
	for key, value := range annotations {
		result[key] = value
	}
	return result
}

func archiveReference(value string) (string, error) {
	ref, err := name.ParseReference(value)
	if err != nil {
		return "", err
	}
	canonical := ref.Name()
	if strings.HasPrefix(canonical, "index.docker.io/") {
		canonical = "docker.io/" + strings.TrimPrefix(canonical, "index.docker.io/")
	}
	return canonical, nil
}

func archiveJSON(reader io.Reader, target interface{}) error {
	decoder := json.NewDecoder(io.LimitReader(reader, archiveMetadataLimit+1))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		return err
	}
	var extra interface{}
	if err := decoder.Decode(&extra); err != io.EOF {
		return fmt.Errorf("expected one JSON value")
	}
	return nil
}

func archivePlatformKey(platform v1.Platform) string {
	raw, _ := json.Marshal(platform)
	return string(raw)
}

// ArchiveExportOptions optionally selects one platform, renames one image, or
// annotates the outer archive index without changing any referenced image blob.
// A nil Platform preserves the complete source index and all its platforms.
type ArchiveExportOptions struct {
	Platform    *v1.Platform
	Name        string
	Annotations map[string]string
}

// ExportOCI writes full local closures without consulting a registry.
func (p *Provider) ExportOCI(writer io.Writer, references []string) error {
	return p.ExportOCIWithOptions(writer, references, ArchiveExportOptions{})
}

func (p *Provider) ExportOCIWithOptions(writer io.Writer, references []string, options ArchiveExportOptions) error {
	if len(references) == 0 {
		return fmt.Errorf("at least one image reference is required")
	}
	if options.Name != "" && len(references) != 1 {
		return fmt.Errorf("name override requires exactly one image")
	}
	if err := p.Lock(); err != nil {
		return err
	}
	defer p.Unlock()
	index, err := p.cache.ImageIndex()
	if err != nil {
		return err
	}
	manifest, err := index.IndexManifest()
	if err != nil {
		return err
	}
	available := map[string]v1.Descriptor{}
	for _, desc := range manifest.Manifests {
		ref, err := archiveReference(desc.Annotations[imagespec.AnnotationRefName])
		if err != nil || desc.Annotations[imagespec.AnnotationRefName] == "" {
			continue
		}
		if _, exists := available[ref]; exists {
			return fmt.Errorf("duplicate cache reference %s", ref)
		}
		available[ref] = desc
	}
	graph := newOCIArchiveGraph(p.dir)
	inspection := ArchiveInspection{SchemaVersion: 1, Annotations: copyArchiveAnnotations(options.Annotations)}
	selected := map[string]bool{}
	for _, input := range references {
		ref, err := archiveReference(input)
		if err != nil {
			return err
		}
		if selected[ref] {
			return fmt.Errorf("duplicate export reference %s", ref)
		}
		selected[ref] = true
		desc, exists := available[ref]
		if !exists {
			return fmt.Errorf("image %s is not in the local cache", ref)
		}
		desc = *desc.DeepCopy()
		if options.Platform != nil {
			desc, err = selectArchivePlatform(p.dir, desc, *options.Platform)
			if err != nil {
				return fmt.Errorf("exporting %s: %w", ref, err)
			}
		}
		exportRef := ref
		if options.Name != "" {
			exportRef, err = archiveReference(options.Name)
			if err != nil {
				return err
			}
		}
		if desc.Annotations == nil {
			desc.Annotations = map[string]string{}
		}
		desc.Annotations[imagespec.AnnotationRefName] = exportRef
		if _, exists := desc.Annotations["io.containerd.image.name"]; exists {
			desc.Annotations["io.containerd.image.name"] = exportRef
		}
		image, err := graph.image(exportRef, desc)
		if err != nil {
			return fmt.Errorf("exporting %s: %w", ref, err)
		}
		inspection.Images = append(inspection.Images, image)
	}
	return writeOCIArchive(writer, inspection, graph)
}

func archiveIndex(inspection ArchiveInspection) v1.IndexManifest {
	index := v1.IndexManifest{SchemaVersion: 2, MediaType: types.OCIImageIndex,
		Annotations: copyArchiveAnnotations(inspection.Annotations)}
	for _, image := range inspection.Images {
		index.Manifests = append(index.Manifests, image.Descriptor)
	}
	return index
}
