package main

import (
	"encoding/json"
	"os"

	cachepkg "github.com/linuxkit/linuxkit/src/cmd/linuxkit/cache"
	"github.com/spf13/cobra"
)

func ociCmd() *cobra.Command {
	cmd := &cobra.Command{Use: "oci", Short: "Work with OCI image archives independently of the LinuxKit cache"}
	cmd.AddCommand(ociInspectCmd())
	return cmd
}

func ociArchiveOpen(cmd *cobra.Command, filename string) (*cachepkg.OCIArchive, error) {
	if filename == "-" {
		return cachepkg.ReadOCIArchive(cmd.InOrStdin())
	}
	file, err := os.Open(filename)
	if err != nil {
		return nil, err
	}
	defer func() { _ = file.Close() }()
	return cachepkg.ReadOCIArchive(file)
}

func ociInspectCmd() *cobra.Command {
	return &cobra.Command{
		Use: "inspect ARCHIVE", Short: "Validate an OCI archive and describe its images as JSON", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			archive, err := ociArchiveOpen(cmd, args[0])
			if err != nil {
				return err
			}
			defer func() { _ = archive.Close() }()
			encoder := json.NewEncoder(cmd.OutOrStdout())
			encoder.SetIndent("", "  ")
			return encoder.Encode(archive.Inspection())
		},
	}
}
