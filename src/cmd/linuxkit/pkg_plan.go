package main

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"github.com/containerd/platforms"
	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/pkglib"
	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/registry"
	"github.com/spf13/cobra"
)

func pkgPlanCmd() *cobra.Command {
	var requested string
	var timeout time.Duration
	cmd := &cobra.Command{
		Use: "plan PATH [PATH...]", Short: "Check published package platforms without building or pulling layers",
		Long: `Resolve package tags using the same inputs as pkg show-tag, then report
published root/platform digests and missing runtime platforms as JSON. This does
not inspect local caches or contact Docker/BuildKit. Only a confirmed missing
root manifest or target platform is absence; failed registry lookups are errors.`,
		Args: cobra.MinimumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			if timeout <= 0 {
				return fmt.Errorf("--timeout must be positive")
			}
			var selected []v1.Platform
			if cmd.Flags().Changed("platforms") {
				seen := map[string]bool{}
				for _, value := range strings.Split(requested, ",") {
					parsed, err := platforms.Parse(value)
					if err != nil || parsed.OS == "" || parsed.Architecture == "" || !strings.Contains(value, "/") {
						return fmt.Errorf("invalid OS/architecture[/variant] platform %q", value)
					}
					parsed = platforms.Normalize(parsed)
					key := platforms.Format(parsed)
					if seen[key] {
						return fmt.Errorf("duplicate platform %s", key)
					}
					seen[key] = true
					selected = append(selected, v1.Platform{OS: parsed.OS, Architecture: parsed.Architecture, Variant: parsed.Variant})
				}
			}
			pkgs, err := pkglib.NewFromConfig(pkglibConfig, args...)
			if err != nil {
				return err
			}
			result := struct {
				SchemaVersion int                          `json:"schema_version"`
				Images        []registry.ImageAvailability `json:"images"`
			}{SchemaVersion: 1, Images: []registry.ImageAvailability{}}
			ctx, cancel := context.WithTimeout(cmd.Context(), timeout)
			defer cancel()
			for _, pkg := range pkgs {
				wanted := selected
				if len(wanted) == 0 {
					for _, arch := range pkg.Arches() {
						wanted = append(wanted, v1.Platform{OS: "linux", Architecture: arch})
					}
				}
				ref, err := name.ParseReference(pkg.FullTag())
				if err != nil {
					return err
				}
				availability, err := registry.ResolvePlatforms(ctx, ref, wanted, remote.WithAuthFromKeychain(authn.DefaultKeychain))
				if err != nil {
					return err
				}
				availability.Reference = pkg.FullTag()
				result.Images = append(result.Images, availability)
			}
			encoder := json.NewEncoder(cmd.OutOrStdout())
			encoder.SetIndent("", "  ")
			return encoder.Encode(result)
		},
	}
	cmd.Flags().StringVar(&requested, "platforms", "", "Comma-separated OS/architecture[/variant] targets (default: package architectures)")
	cmd.Flags().DurationVar(&timeout, "timeout", time.Minute, "Deadline for all registry metadata lookups")
	return cmd
}
