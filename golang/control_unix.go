//go:build !windows

package main

import (
	"fmt"
	"os"
	"strconv"
	"syscall"
)

func control() (*os.File, error) {
	fd, err := strconv.Atoi(os.Getenv("IRIPPYBOX_FD"))
	if err != nil || fd < 3 {
		return nil, fmt.Errorf("missing irippybox control socket")
	}
	os.Unsetenv("IRIPPYBOX_FD")
	syscall.CloseOnExec(fd)
	return os.NewFile(uintptr(fd), "irippybox"), nil
}
