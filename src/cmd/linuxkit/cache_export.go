package main

import (
	"fmt"
	"io"
	"runtime"

	"github.com/containerd/containerd/v2/pkg/reference"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	cachepkg "github.com/linuxkit/linuxkit/src/cmd/linuxkit/cache"
	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/util"
	imagespec "github.com/opencontainers/image-spec/specs-go/v1"
	"github.com/spf13/cobra"
)

func cacheExportCmd() *cobra.Command {
	var platform, outputFile, format, tagName string
	var annotationValues []string
	cmd := &cobra.Command{
		Use:   "export IMAGE [IMAGE...]",
		Short: "Export selected cached images as OCI layout, including all platforms by default",
		Long: `Export explicitly named cached images without contacting a registry.
OCI export includes every referenced platform and attestation unless --platform
selects one runtime image. An image reference is required; this does not export
the entire cache. Docker and filesystem formats export one image and default to
linux/<host architecture>; --platform overrides that selection.`,
		Args: cobra.MinimumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			annotations, err := cacheArchiveAnnotations(annotationValues)
			if err != nil {
				return err
			}
			if format != "oci" && format != "docker" && format != "filesystem" {
				return fmt.Errorf("unknown export format %q", format)
			}
			if len(annotations) != 0 && format != "oci" {
				return fmt.Errorf("--annotation requires --format oci")
			}
			var selected *v1.Platform
			if cmd.Flags().Changed("platform") {
				var err error
				selected, err = v1.ParsePlatform(platform)
				if err != nil || selected.OS == "" || selected.Architecture == "" {
					return fmt.Errorf("--platform must specify OS/architecture, optionally /variant: %q", platform)
				}
			}
			if tagName != "" && len(args) != 1 {
				return fmt.Errorf("--name requires exactly one image")
			}
			if format != "oci" {
				if len(args) != 1 {
					return fmt.Errorf("%s export requires exactly one image", format)
				}
				if selected == nil {
					selected = &v1.Platform{OS: "linux", Architecture: runtime.GOARCH}
				}
			}
			return cacheArchiveOutput(cmd, outputFile, func(writer io.Writer) error {
				p, err := cachepkg.NewProvider(cacheDir)
				if err != nil {
					return err
				}
				if format == "oci" {
					return p.ExportOCIWithOptions(writer, args, cachepkg.ArchiveExportOptions{
						Platform: selected, Name: tagName, Annotations: annotations})
				}
				fullname := util.ReferenceExpand(args[0])
				ref, err := reference.Parse(fullname)
				if err != nil {
					return err
				}
				desc, err := p.FindDescriptor(&ref)
				if err != nil {
					return err
				}
				if desc == nil {
					return fmt.Errorf("image %s is not in the local cache", fullname)
				}
				src := p.NewSource(&ref, &imagespec.Platform{OS: selected.OS, Architecture: selected.Architecture, Variant: selected.Variant}, desc)
				var reader io.ReadCloser
				if format == "docker" {
					if tagName != "" {
						fullname = util.ReferenceExpand(tagName)
					}
					reader, err = src.V1TarReader(fullname)
				} else {
					reader, err = src.TarReader()
				}
				if err != nil {
					return err
				}
				defer func() { _ = reader.Close() }()
				_, err = io.Copy(writer, reader)
				return err
			})
		},
	}
	cmd.Flags().StringVar(&platform, "platform", "", "Export only this OS/architecture[/variant]; defaults to all platforms for OCI, linux/<host architecture> for docker/filesystem")
	cmd.Flags().StringVar(&outputFile, "outfile", "", "Output tar archive, or '-' for stdout (required)")
	cmd.Flags().StringVar(&format, "format", "oci", "Export format: oci, docker, or filesystem")
	cmd.Flags().StringVar(&tagName, "name", "", "Override the exported name (one image only)")
	cmd.Flags().StringArrayVar(&annotationValues, "annotation", nil, "Outer OCI index annotation KEY=VALUE (repeatable)")
	return cmd
}
