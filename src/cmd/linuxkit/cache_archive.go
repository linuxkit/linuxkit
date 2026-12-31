package main

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"github.com/spf13/cobra"
)

func cacheArchiveAnnotations(values []string) (map[string]string, error) {
	if len(values) == 0 {
		return nil, nil
	}
	annotations := make(map[string]string, len(values))
	for _, value := range values {
		key, content, ok := strings.Cut(value, "=")
		if !ok || key == "" {
			return nil, fmt.Errorf("--annotation must be KEY=VALUE with a nonempty key: %q", value)
		}
		if _, exists := annotations[key]; exists {
			return nil, fmt.Errorf("duplicate --annotation key %q", key)
		}
		annotations[key] = content
	}
	return annotations, nil
}

func cacheArchiveOutput(cmd *cobra.Command, filename string, write func(io.Writer) error) error {
	if filename == "" {
		return fmt.Errorf("--outfile is required")
	}
	if filename == "-" {
		return write(cmd.OutOrStdout())
	}
	file, err := os.CreateTemp(filepath.Dir(filename), ".linuxkit-archive-*")
	if err != nil {
		return err
	}
	defer func() { _ = os.Remove(file.Name()) }()
	if err := write(file); err != nil {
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
