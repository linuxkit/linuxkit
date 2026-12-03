package build

import (
	"context"
	"io"

	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/dockercontext"
)

// dockerRun pins inspect, pull and run to the same explicitly resolved context.
// It pulls only an image the daemon lacks, so preloaded images work without network.
// runEnv supplies container environment variables, not endpoint overrides.
func dockerRun(dockerContext string, input io.Reader, output io.Writer, img string, runEnv []string, imageArgs ...string) error {
	selection, err := dockercontext.Resolve(dockerContext)
	if err != nil {
		return err
	}
	if selection.Run(context.Background(), nil, io.Discard, io.Discard, "image", "inspect", img) != nil {
		if err := selection.Run(context.Background(), nil, nil, nil, "pull", img); err != nil {
			return err
		}
	}
	args := []string{"run", "--network=none", "--log-driver=none", "--rm", "-i"}
	for _, e := range runEnv {
		args = append(args, "-e", e)
	}
	args = append(args, img)
	args = append(args, imageArgs...)
	return selection.Run(context.Background(), input, output, nil, args...)
}
