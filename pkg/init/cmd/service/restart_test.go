package main

import (
	"context"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	containersapi "github.com/containerd/containerd/api/services/containers/v1"
	tasksapi "github.com/containerd/containerd/api/services/tasks/v1"
	"github.com/containerd/containerd/api/types/task"
	"github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/core/runtime/restart"
	"github.com/containerd/containerd/v2/core/runtime/v2/logging"
	"github.com/containerd/containerd/v2/pkg/namespaces"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/emptypb"
)

// oneContainer is a containerd with the container "test".
type oneContainer struct {
	containersapi.UnimplementedContainersServer

	mu      sync.Mutex
	labels  map[string]string
	deleted bool
}

func (c *oneContainer) container() *containersapi.Container {
	return &containersapi.Container{
		ID:      "test",
		Labels:  c.labels,
		Runtime: &containersapi.Container_Runtime{Name: "io.containerd.runc.v2"},
	}
}

func (c *oneContainer) Get(context.Context, *containersapi.GetContainerRequest) (*containersapi.GetContainerResponse, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return &containersapi.GetContainerResponse{Container: c.container()}, nil
}

func (c *oneContainer) Update(_ context.Context, r *containersapi.UpdateContainerRequest) (*containersapi.UpdateContainerResponse, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.labels = r.Container.Labels
	return &containersapi.UpdateContainerResponse{Container: c.container()}, nil
}

func (c *oneContainer) Delete(context.Context, *containersapi.DeleteContainerRequest) (*emptypb.Empty, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.deleted = true
	return &emptypb.Empty{}, nil
}

// oneTask is the running task of oneContainer. It shows up only once visible
// is closed, as when the restart monitor is still creating it.
type oneTask struct {
	tasksapi.UnimplementedTasksServer

	visible chan struct{}
	killed  chan struct{}
	deleted chan struct{}
}

func closed(ch chan struct{}) bool {
	select {
	case <-ch:
		return true
	default:
		return false
	}
}

func (s *oneTask) Get(context.Context, *tasksapi.GetRequest) (*tasksapi.GetResponse, error) {
	if !closed(s.visible) || closed(s.deleted) {
		return nil, status.Error(codes.NotFound, "task not found")
	}
	st := task.Status_RUNNING
	if closed(s.killed) {
		st = task.Status_STOPPED
	}
	return &tasksapi.GetResponse{Process: &task.Process{ID: "test", Pid: 1, Status: st}}, nil
}

func (s *oneTask) Kill(context.Context, *tasksapi.KillRequest) (*emptypb.Empty, error) {
	close(s.killed)
	return &emptypb.Empty{}, nil
}

func (s *oneTask) Wait(ctx context.Context, _ *tasksapi.WaitRequest) (*tasksapi.WaitResponse, error) {
	select {
	case <-s.killed:
		return &tasksapi.WaitResponse{ExitStatus: 137}, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (s *oneTask) Delete(context.Context, *tasksapi.DeleteTaskRequest) (*tasksapi.DeleteResponse, error) {
	close(s.deleted)
	return &tasksapi.DeleteResponse{ID: "test", Pid: 1, ExitStatus: 137}, nil
}

func TestRemoveContainer(t *testing.T) {
	defer func(d time.Duration) { restartSettleTime = d }(restartSettleTime)
	restartSettleTime = time.Second

	for _, tt := range []struct {
		name    string
		policy  bool
		visible time.Duration // when the task shows up, negative for never
	}{
		{name: "running", visible: 0},
		{name: "exited and gone", visible: -1},
		{name: "running with a policy", policy: true, visible: 0},
		{name: "being restarted", policy: true, visible: 300 * time.Millisecond},
	} {
		t.Run(tt.name, func(t *testing.T) {
			sock := filepath.Join(t.TempDir(), "containerd.sock")
			l, err := net.Listen("unix", sock)
			if err != nil {
				t.Fatal(err)
			}
			container := &oneContainer{labels: map[string]string{"other": "kept"}}
			if tt.policy {
				container.labels[restart.StatusLabel] = "running"
				container.labels[restart.PolicyLabel] = "always"
			}
			task := &oneTask{visible: make(chan struct{}), killed: make(chan struct{}), deleted: make(chan struct{})}
			switch {
			case tt.visible == 0:
				close(task.visible)
			case tt.visible > 0:
				time.AfterFunc(tt.visible, func() { close(task.visible) })
			}
			srv := grpc.NewServer()
			containersapi.RegisterContainersServer(srv, container)
			tasksapi.RegisterTasksServer(srv, task)
			go func() { _ = srv.Serve(l) }()
			defer srv.Stop()

			c, err := client.New(sock)
			if err != nil {
				t.Fatal(err)
			}
			defer c.Close()
			ctx := namespaces.WithNamespace(context.Background(), defaultContainerdNamespace)
			ctr, err := c.LoadContainer(ctx, "test")
			if err != nil {
				t.Fatal(err)
			}

			start := time.Now()
			if err := removeContainer(ctx, ctr); err != nil {
				t.Fatal(err)
			}
			if !tt.policy && time.Since(start) >= restartSettleTime {
				t.Error("waited for a restart without a policy")
			}
			if !container.deleted {
				t.Error("the container was not deleted")
			}
			if tt.visible >= 0 && !closed(task.deleted) {
				t.Error("the task was left behind")
			}
			if len(container.labels) != 1 || container.labels["other"] != "kept" {
				t.Errorf("expected only the restart labels to be removed, got %v", container.labels)
			}
		})
	}
}

func TestLogServiceAppends(t *testing.T) {
	dir := t.TempDir()
	logger := &fileLog{dir: dir}
	for _, n := range []string{"test", "test.out"} {
		if err := os.WriteFile(filepath.Join(dir, n+".log"), []byte("first start\n"), 0644); err != nil {
			t.Fatal(err)
		}
	}

	ready := false
	err := logService(logger, &logging.Config{
		ID:     "test",
		Stdout: strings.NewReader("to stdout\n"),
		Stderr: strings.NewReader("to stderr\n"),
	}, func() error {
		ready = true
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if !ready {
		t.Error("the shim was not told that the logger is ready")
	}

	for n, want := range map[string]string{
		"test.out": "first start\nto stdout\n",
		"test":     "first start\nto stderr\n",
	} {
		got, err := os.ReadFile(filepath.Join(dir, n+".log"))
		if err != nil {
			t.Fatal(err)
		}
		if string(got) != want {
			t.Errorf("%s.log: expected %q, got %q", n, want, got)
		}
	}
}

func TestLogServiceDiscardsWithoutLog(t *testing.T) {
	logger := &fileLog{dir: filepath.Join(t.TempDir(), "missing")}
	stdout := strings.NewReader("to stdout\n")
	stderr := strings.NewReader("to stderr\n")
	ready := false
	err := logService(logger, &logging.Config{ID: "test", Stdout: stdout, Stderr: stderr}, func() error {
		ready = true
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if !ready {
		t.Error("the shim was not told that the logger is ready")
	}
	if stdout.Len() != 0 || stderr.Len() != 0 {
		t.Error("the output was not read to the end")
	}
}

// TestRemoteLogFailsWithoutLogger checks that writes do not block for ever
// once the logging daemon has gone.
func TestRemoteLogFailsWithoutLogger(t *testing.T) {
	defer func(s string) { logWriteSocket = s }(logWriteSocket)
	logWriteSocket = filepath.Join(t.TempDir(), "log.sock")
	daemon, err := net.ListenUnixgram("unixgram", &net.UnixAddr{Name: logWriteSocket, Net: "unixgram"})
	if err != nil {
		t.Fatal(err)
	}
	w, err := (&remoteLog{}).Append("test")
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	// closing the socket drops the descriptor which was sent to it
	daemon.Close()

	done := make(chan error, 1)
	go func() {
		buf := make([]byte, 1<<20)
		_, err := w.Write(buf)
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil {
			t.Error("write succeeded without a logger")
		}
	case <-time.After(10 * time.Second):
		t.Error("write blocked without a logger")
	}
}

type fullDisk struct{}

func (fullDisk) Write([]byte) (int, error) {
	return 0, errors.New("no space left on device")
}

func TestCopyLogReadsToTheEndOnWriteError(t *testing.T) {
	r, w := io.Pipe()
	done := make(chan struct{})
	go func() {
		defer close(done)
		copyLog(fullDisk{}, r)
	}()
	for i := 0; i < 3; i++ {
		// would block for ever if nobody read
		if _, err := w.Write([]byte("line\n")); err != nil {
			t.Fatal(err)
		}
	}
	w.Close()
	<-done
}
