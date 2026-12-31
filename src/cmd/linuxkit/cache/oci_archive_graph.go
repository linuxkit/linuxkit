package cache

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"

	v1 "github.com/google/go-containerregistry/pkg/v1"
)

type archiveNode struct {
	descriptor v1.Descriptor
	children   []v1.Descriptor
	config     *v1.ConfigFile
	declared   string
}

type archiveGraph struct {
	dir    string
	nodes  map[v1.Hash]*archiveNode
	active map[v1.Hash]bool
}

func newOCIArchiveGraph(dir string) *archiveGraph {
	return &archiveGraph{dir: dir, nodes: map[v1.Hash]*archiveNode{}, active: map[v1.Hash]bool{}}
}

func archiveHash(hash v1.Hash) error {
	if hash.Algorithm != "sha256" || len(hash.Hex) != 64 {
		return fmt.Errorf("unsupported or invalid digest %q", hash.String())
	}
	if _, err := hex.DecodeString(hash.Hex); err != nil {
		return fmt.Errorf("invalid digest %q", hash.String())
	}
	if hash.Hex != strings.ToLower(hash.Hex) {
		return fmt.Errorf("digest must be lowercase: %s", hash)
	}
	return nil
}

func archiveBlobPath(dir string, digest v1.Hash) string {
	return filepath.Join(dir, "blobs", digest.Algorithm, digest.Hex)
}

func checkOCIArchiveBlob(path string, desc v1.Descriptor) error {
	if err := archiveHash(desc.Digest); err != nil {
		return err
	}
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() || info.Size() != desc.Size || desc.Size < 0 {
		return fmt.Errorf("invalid file type or size for %s (expected %d bytes)", desc.Digest, desc.Size)
	}
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer func() { _ = file.Close() }()
	hash, _, err := v1.SHA256(file)
	if err != nil {
		return err
	}
	if hash != desc.Digest {
		return fmt.Errorf("digest mismatch for %s", desc.Digest)
	}
	return nil
}

func (g *archiveGraph) visit(desc v1.Descriptor) (*archiveNode, error) {
	if err := archiveHash(desc.Digest); err != nil {
		return nil, err
	}
	if len(desc.Data) != 0 {
		hash, size, err := v1.SHA256(bytes.NewReader(desc.Data))
		if err != nil || hash != desc.Digest || size != desc.Size {
			return nil, fmt.Errorf("invalid inline data for %s", desc.Digest)
		}
	}
	if g.active[desc.Digest] {
		return nil, fmt.Errorf("descriptor cycle at %s", desc.Digest)
	}
	if node, exists := g.nodes[desc.Digest]; exists {
		if node.descriptor.Size != desc.Size {
			return nil, fmt.Errorf("conflicting descriptors for %s", desc.Digest)
		}
		if !desc.MediaType.IsIndex() && !desc.MediaType.IsImage() {
			return node, nil
		}
		if node.descriptor.MediaType.IsIndex() || node.descriptor.MediaType.IsImage() {
			if node.descriptor.MediaType != desc.MediaType &&
				(node.declared != "" || node.descriptor.MediaType.IsIndex() != desc.MediaType.IsIndex()) {
				return nil, fmt.Errorf("conflicting manifest media types for %s", desc.Digest)
			}
			return node, nil
		}
		// A JSON blob first seen as opaque layer data may also be a manifest.
		// Parse it in that role without forbidding shared Docker/OCI configs.
	}
	path := archiveBlobPath(g.dir, desc.Digest)
	if err := checkOCIArchiveBlob(path, desc); err != nil {
		return nil, fmt.Errorf("blob %s: %w", desc.Digest, err)
	}
	node := &archiveNode{descriptor: desc}
	g.nodes[desc.Digest] = node
	g.active[desc.Digest] = true
	defer delete(g.active, desc.Digest)
	if !desc.MediaType.IsIndex() && !desc.MediaType.IsImage() {
		return node, nil
	}
	if desc.Size > archiveMetadataLimit {
		return nil, fmt.Errorf("manifest %s exceeds metadata size limit", desc.Digest)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if desc.MediaType.IsIndex() {
		var manifest v1.IndexManifest
		if err := json.Unmarshal(raw, &manifest); err != nil {
			return nil, err
		}
		if manifest.SchemaVersion != 2 || (manifest.MediaType != "" && manifest.MediaType != desc.MediaType) {
			return nil, fmt.Errorf("invalid index metadata for %s", desc.Digest)
		}
		node.children = manifest.Manifests
		node.declared = string(manifest.MediaType)
	} else {
		var manifest v1.Manifest
		if err := json.Unmarshal(raw, &manifest); err != nil {
			return nil, err
		}
		if manifest.SchemaVersion != 2 || (manifest.MediaType != "" && manifest.MediaType != desc.MediaType) {
			return nil, fmt.Errorf("invalid manifest metadata for %s", desc.Digest)
		}
		node.children = append([]v1.Descriptor{manifest.Config}, manifest.Layers...)
		node.declared = string(manifest.MediaType)
		if manifest.Config.Size > archiveMetadataLimit {
			return nil, fmt.Errorf("configuration exceeds metadata size limit")
		}
	}
	for _, child := range node.children {
		if _, err := g.visit(child); err != nil {
			return nil, err
		}
	}
	if desc.MediaType.IsImage() {
		configBytes, err := os.ReadFile(archiveBlobPath(g.dir, node.children[0].Digest))
		if err != nil {
			return nil, err
		}
		node.config = new(v1.ConfigFile)
		if err := json.Unmarshal(configBytes, node.config); err != nil {
			return nil, fmt.Errorf("invalid image configuration: %w", err)
		}
	}
	return node, nil
}

func (g *archiveGraph) leaves(desc v1.Descriptor) ([]v1.Descriptor, error) {
	node, err := g.visit(desc)
	if err != nil {
		return nil, err
	}
	if !desc.MediaType.IsIndex() {
		if !desc.MediaType.IsImage() {
			return nil, fmt.Errorf("expected an image or index, got %s", desc.MediaType)
		}
		return []v1.Descriptor{desc}, nil
	}
	var leaves []v1.Descriptor
	for _, child := range node.children {
		children, err := g.leaves(child)
		if err != nil {
			return nil, err
		}
		leaves = append(leaves, children...)
	}
	return leaves, nil
}

func (g *archiveGraph) image(ref string, desc v1.Descriptor) (ArchiveImage, error) {
	image := ArchiveImage{Reference: ref, Descriptor: desc, Platforms: []ArchivePlatform{}}
	leaves, err := g.leaves(desc)
	if err != nil {
		return image, err
	}
	platforms := map[string]ArchivePlatform{}
	for _, leaf := range leaves {
		config := g.nodes[leaf.Digest].config
		if leaf.Annotations["vnd.docker.reference.type"] == "attestation-manifest" ||
			(config.OS == "unknown" && config.Architecture == "unknown") {
			continue
		}
		platform := config.Platform()
		if platform == nil || platform.OS == "" || platform.Architecture == "" {
			return image, fmt.Errorf("missing platform in configuration %s", leaf.Digest)
		}
		if leaf.Platform != nil {
			if leaf.Platform.OS != platform.OS || leaf.Platform.Architecture != platform.Architecture ||
				(leaf.Platform.Variant != "" && platform.Variant != "" && leaf.Platform.Variant != platform.Variant) {
				return image, fmt.Errorf("platform descriptor/configuration mismatch for %s", leaf.Digest)
			}
			platform = leaf.Platform.DeepCopy()
		}
		entry := ArchivePlatform{Platform: *platform, Descriptor: leaf, Labels: config.Config.Labels}
		key := archivePlatformKey(*platform)
		if previous, exists := platforms[key]; exists && !reflect.DeepEqual(previous, entry) {
			return image, fmt.Errorf("conflicting platform %s in %s", platform, ref)
		}
		platforms[key] = entry
	}
	keys := make([]string, 0, len(platforms))
	for key := range platforms {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		image.Platforms = append(image.Platforms, platforms[key])
	}
	return image, nil
}
