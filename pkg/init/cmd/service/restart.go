package main

import (
	"context"
	"io"
	"sync"
	"time"

	"github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/core/runtime/restart"
	"github.com/containerd/containerd/v2/core/runtime/v2/logging"
	"github.com/containerd/containerd/v2/pkg/cio"
	"github.com/containerd/errdefs"
	"github.com/pkg/errors"
	log "github.com/sirupsen/logrus"
)

// logDriverCommand is run by the containerd shim, not by users, to log the
// output of a restarted service.
const logDriverCommand = "log-driver"

// restartSettleTime is how long to wait for a task which containerd may be
// creating. It is normally much longer than that takes.
var restartSettleTime = 3 * time.Second

// enableRestart makes the restart monitor of containerd start the service
// again when it exits, as set by policy.
func enableRestart(ctx context.Context, ctr client.Container, policy string) error {
	if policy == "" || policy == "no" {
		return nil
	}
	p, err := restart.NewPolicy(policy)
	if err != nil {
		return err
	}
	// containerd cannot reuse the log files or FIFOs of the first start, so
	// the shim passes the output to this binary.
	logURI, err := cio.LogURIGenerator("binary", installPath, map[string]string{logDriverCommand: ""})
	if err != nil {
		return err
	}
	_, err = ctr.SetLabels(ctx, map[string]string{
		restart.StatusLabel: string(client.Running),
		restart.PolicyLabel: p.String(),
		restart.LogURILabel: logURI.String(),
	})
	return err
}

// removeContainer kills the task of ctr, if it has one, and deletes ctr.
func removeContainer(ctx context.Context, ctr client.Container) error {
	labels, err := ctr.Labels(ctx)
	if err != nil {
		return errors.Wrap(err, "getting labels")
	}
	var deadline time.Time
	if _, ok := labels[restart.StatusLabel]; ok {
		if err := ctr.Update(ctx, restart.WithNoRestarts); err != nil {
			return errors.Wrap(err, "disabling restart")
		}
		// The restart monitor may have decided to start the service just
		// before, and its task is not visible while it is being created. It
		// would outlive the container, so wait for it.
		deadline = time.Now().Add(restartSettleTime)
	}
	for {
		err := removeTask(ctx, ctr)
		if time.Now().After(deadline) {
			// Try even if the task failed: this is refused while it is running.
			if deleteErr := ctr.Delete(ctx); err == nil {
				err = errors.Wrap(deleteErr, "deleting container")
			}
			return err
		}
		time.Sleep(100 * time.Millisecond)
	}
}

func removeTask(ctx context.Context, ctr client.Container) error {
	task, err := ctr.Task(ctx, nil)
	if err != nil {
		if errdefs.IsNotFound(err) {
			return nil
		}
		return errors.Wrap(err, "getting task")
	}

	if _, err := task.Delete(ctx, client.WithProcessKill); err != nil && !errdefs.IsNotFound(err) {
		return errors.Wrap(err, "killing task")
	}
	return nil
}

func logDriverCmd() {
	logging.Run(func(_ context.Context, config *logging.Config, ready func() error) error {
		return logService(GetLog(varLogDir), config, ready)
	})
}

// logService copies the output of a service to the same logs as start does,
// until the service closes it. As on start, output which cannot be logged is
// discarded: without a reader the service would be killed by SIGPIPE.
func logService(logger Log, config *logging.Config, ready func() error) error {
	open := func(n string) io.WriteCloser {
		w, err := logger.Append(n)
		if err != nil {
			log.WithError(err).Errorf("discarding output: cannot open log %s", n)
			return nopCloser{io.Discard}
		}
		return w
	}
	stdout := open(config.ID + ".out")
	defer stdout.Close()
	stderr := open(config.ID)
	defer stderr.Close()

	if err := ready(); err != nil {
		return err
	}

	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		copyLog(stdout, config.Stdout)
	}()
	go func() {
		defer wg.Done()
		copyLog(stderr, config.Stderr)
	}()
	wg.Wait()
	return nil
}

type nopCloser struct{ io.Writer }

func (nopCloser) Close() error { return nil }

// copyLog reads src to the end even if dst fails, for example on a full disk,
// as the service would block or be killed on a write to a pipe nobody reads.
func copyLog(dst io.Writer, src io.Reader) {
	if _, err := io.Copy(dst, src); err != nil {
		_, _ = io.Copy(io.Discard, src)
	}
}
