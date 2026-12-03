package build

import (
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

// fakeDocker installs a docker CLI that records its arguments and has the
// image locally only when haveImage is set; "run" always fails with a diagnostic.
func fakeDocker(t *testing.T, haveImage bool) (calls string) {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("fixture uses a shell script")
	}
	dir := t.TempDir()
	calls = filepath.Join(dir, "calls")
	t.Setenv("DOCKER_CONFIG", dir)
	t.Setenv("DOCKER_CONTEXT", "ambient")
	t.Setenv("DOCKER_HOST", "")
	t.Setenv("DOCKER_TEST_CALLS", calls)
	have := ""
	if haveImage {
		have = "1"
	}
	t.Setenv("DOCKER_TEST_HAVE_IMAGE", have)
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	script := `#!/bin/sh
printf '%s\n' "$*" >> "$DOCKER_TEST_CALLS"
shift 4
if [ "$1 $2" = "image inspect" ] && [ -z "$DOCKER_TEST_HAVE_IMAGE" ]; then
 echo "Error: No such image: $3" >&2
 exit 1
fi
if [ "$1" = run ]; then
 echo 'helper runtime diagnostic' >&2
 exit 1
fi
`
	if err := os.WriteFile(filepath.Join(dir, "docker"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	return calls
}

func dockerCalls(t *testing.T, calls string) []string {
	t.Helper()
	b, err := os.ReadFile(calls)
	if err != nil {
		t.Fatal(err)
	}
	return strings.Split(strings.TrimSpace(string(b)), "\n")
}

func TestDockerHelperPinsPullAndRunContext(t *testing.T) {
	calls := fakeDocker(t, false)
	err := dockerRun("selected", strings.NewReader("input"), io.Discard, "helper", []string{"TARGETARCH=arm64"}, "arg")
	if err == nil || !strings.Contains(err.Error(), "helper runtime diagnostic") {
		t.Fatalf("lost helper diagnostic: %v", err)
	}
	lines := dockerCalls(t, calls)
	if len(lines) != 3 || !strings.Contains(lines[0], "--context selected image inspect helper") ||
		!strings.Contains(lines[1], "--context selected pull helper") || !strings.Contains(lines[2], "--context selected run") {
		t.Fatalf("context not pinned: %q", lines)
	}
}

// A converter image already in the daemon must not be pulled, so builds work without network.
func TestDockerHelperSkipsPullForLocalImage(t *testing.T) {
	calls := fakeDocker(t, true)
	_ = dockerRun("selected", strings.NewReader("input"), io.Discard, "helper", nil)
	lines := dockerCalls(t, calls)
	if len(lines) != 2 || !strings.Contains(lines[0], "--context selected image inspect helper") || !strings.Contains(lines[1], "--context selected run") {
		t.Fatalf("expected inspect then run without pull: %q", lines)
	}
}
