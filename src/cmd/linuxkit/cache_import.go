package main

import (
	cachepkg "github.com/linuxkit/linuxkit/src/cmd/linuxkit/cache"
	"github.com/spf13/cobra"
)

func cacheImportCmd() *cobra.Command {
	var replace bool
	cmd := &cobra.Command{
		Use: "import ARCHIVE", Short: "Validate and import images from an OCI-layout tar archive",
		Long: `Validate all referenced OCI image data before updating local cache references.
Use '-' to read stdin. Different existing content requires --replace.
Import replaces references; it does not combine separately built architectures.`,
		Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			archive, err := ociArchiveOpen(cmd, args[0])
			if err != nil {
				return err
			}
			defer func() { _ = archive.Close() }()
			provider, err := cachepkg.NewProvider(cacheDir)
			if err != nil {
				return err
			}
			return provider.ImportOCI(archive, replace)
		},
	}
	cmd.Flags().BoolVar(&replace, "replace", false, "Replace existing references with different content")
	return cmd
}
