package main

import "os"

func control() (*os.File, error) {
	name := os.Getenv("IRIPPYBOX_PIPE")
	os.Unsetenv("IRIPPYBOX_PIPE")
	return os.OpenFile(name, os.O_RDWR, 0)
}
