package main

import (
 "os"
 "path/filepath"
 "strconv"
 "strings"
 "testing"
)

func TestCgroupUnavailableOrUnrelated(t *testing.T) {
 root:=t.TempDir()
 before,peak:=group(root)
 if before!=nil || peak!=nil || delta(before,nil,"usage_usec")!=nil {t.Fatal("missing counters became measured")}
 os.WriteFile(filepath.Join(root,"cgroup.procs"),[]byte("999999999"),0600)
 os.WriteFile(filepath.Join(root,"cpu.stat"),[]byte("usage_usec 150\nthrottled_usec 0\n"),0600)
 if values,_:=group(root);values!=nil {t.Fatal("read unrelated cgroup")}
 os.WriteFile(filepath.Join(root,"cgroup.procs"),[]byte(strconv.Itoa(os.Getpid())),0600)
 values,peak:=group(root)
 if peak!=nil || values["usage_usec"]!=150 || delta(map[string]uint64{"usage_usec":100},values,"usage_usec")!=uint64(50) {t.Fatal("partial sample lost")}
 if delta(values,map[string]uint64{"usage_usec":100},"usage_usec")!=nil {t.Fatal("counter reset became usage")}
}

func TestBoundedPrivateStderr(t *testing.T) {
 var w stderrPrefix
 data:=[]byte("private marker: Read-only file system"+strings.Repeat("x",8192))
 n,e:=w.Write(data)
 if n!=len(data)||e!=nil||len(w.data)!=4096||w.class()!="read_only_fs"{t.Fatal("classification or byte limit")}
 var unknown stderrPrefix
 unknown.Write([]byte("unrecognized private text"))
 if unknown.class()!="unclassified"{t.Fatal("raw bytes exposed")}
}
