/* Fixed diagnostic parent. Only the credential-free synthetic fixture emits a bounded printable stderr excerpt. */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <sys/prctl.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

/* Fixed paths only. Report one checkpoint, never an environment value or path. */
static const char *preflight(void) {
    const char *home=getenv("HOME"), *profile=getenv("CODEX_HOME");
    if(!home || strcmp(home,"/work") || !profile || strcmp(profile,"/profile")) return "env_layout";
    if(getuid()!=65532 || getgid()!=65532) return "identity";
    char cwd[32]; if(!getcwd(cwd,sizeof cwd) || strcmp(cwd,"/work")) return "cwd";
    char files[][64]={"/profile/.arc-probe-XXXXXX","/work/.arc-probe-XXXXXX","/tmp/.arc-probe-XXXXXX"};
    const char *labels[]={"profile_create","home_create","tmp_create"};
    for(size_t i=0;i<3;i++){
        int fd=mkstemp(files[i]); if(fd<0)return labels[i];
        close(fd); if(unlink(files[i])) return "probe_cleanup";
    }
    if(access("/work/snapshot/src/main.rs",R_OK|W_OK)) return "candidate_access";
    if(access("/arc-check/cargo-feedback",X_OK)) return "checker_exec";
    struct stat st;
    if(stat("/arc-check/check.sock",&st)||!S_ISSOCK(st.st_mode))return "checker_socket";
    if(access("/bin/codex-code-mode-host",X_OK)) return "code_mode_exec";
    return "preflight_passed";
}

int main(int argc, char **argv) {
    const char *stage=preflight();
    struct stat profile; int owner=stat("/profile",&profile)==0 && profile.st_uid==geteuid();
    printf("{\"profile_owned_by_worker\":%s,\"checkpoint\":\"%s\",\"seccomp_filter\":%s,\"no_new_privs\":%s}\n",owner?"true":"false",stage,
        prctl(PR_GET_SECCOMP,0,0,0,0)==2?"true":"false",prctl(PR_GET_NO_NEW_PRIVS,0,0,0,0)==1?"true":"false"); fflush(stdout);
    if(strcmp(stage,"preflight_passed")) return 3;
    int fds[2], out[2], status;
    if (argc < 2 || pipe(fds) < 0 || pipe(out) < 0) return 2;
    pid_t pid = fork();
    if (pid < 0) return 2;
    if (!pid) {
        close(out[0]);
        if(dup2(out[1],STDOUT_FILENO)<0) _exit(126);
        close(out[1]);
        close(fds[0]);
        if (dup2(fds[1], STDERR_FILENO) < 0) _exit(126);
        close(fds[1]);
        int nullfd = open("/dev/null", O_RDWR);
        if (nullfd < 0 || dup2(nullfd, STDIN_FILENO)<0) _exit(126);
        close(nullfd);
        argv[0] = "/bin/codex";
        execv(argv[0], argv);
        _exit(errno == ENOENT ? 127 : 126);
    }
    close(out[1]);
    pid_t observer=fork();
    if(observer<0) return 2;
    if(!observer){
        close(fds[0]); close(fds[1]);
        FILE *stream=fdopen(out[0],"r"); if(!stream)_exit(7);
        char line[512]; int level=0;
        while(fgets(line,sizeof line,stream)){
            if(!strncmp(line,"{\"type\":\"thread.started\"",24) && level<1) level=1;
            if(!strncmp(line,"{\"type\":\"turn.started\"",22) && level<2) level=2;
            if(!strncmp(line,"{\"type\":\"turn.completed\"",24)) level=3;
            if(!strchr(line,'\n')) {int ch; while((ch=getc(stream))!=EOF && ch!='\n'){}}
        }
        _exit(ferror(stream)?7:level);
    }
    close(out[0]);
    close(fds[1]);
    char chunk[1024], prefix[8193]={0};
    size_t used=0;
    for (;;) {
        ssize_t n=read(fds[0],chunk,sizeof chunk);
        if (n<0 && errno==EINTR) continue;
        if (n<0) return 2;
        if (!n) break;
        size_t add=(size_t)n;
        if(add>sizeof(prefix)-1-used) add=sizeof(prefix)-1-used;
        memcpy(prefix+used,chunk,add); used+=add;
    }
    close(fds[0]);
    while(waitpid(pid,&status,0)<0) if(errno!=EINTR) return 2;
    const char *category=!used ? "empty" : "unclassified";
    const char *terms[][2]={{"Permission denied","permission_denied"},{"Read-only file system","readonly"},
        {"Operation not permitted","operation_denied"},{"No such file or directory","missing_path"},
        {"Connection refused","connection_refused"},{"MCP startup failed","checker_startup"}};
    for(size_t i=0;i<sizeof terms/sizeof terms[0];i++)
        if(strstr(prefix,terms[i][0])) {category=terms[i][1];break;}
    int rc=WIFEXITED(status)?WEXITSTATUS(status):128+WTERMSIG(status);
    int observed; while(waitpid(observer,&observed,0)<0) if(errno!=EINTR)return 2;
    const char *levels[]={"no_thread","thread_started","turn_started","turn_completed"};
    const char *progress=WIFEXITED(observed)&&WEXITSTATUS(observed)<4?levels[WEXITSTATUS(observed)]:"unavailable";
    printf("{\"cli_checkpoint\":\"%s\",\"startup_probe\":1,\"exit\":%d,\"stderr_category\":\"%s\"}\n",progress,rc,category);
    /* The diagnostic is pinned separately from the live launcher. Keep actual
       error wording while bounding the kube log and removing control bytes. */
    if (rc && used) {
        size_t limit=used<768?used:768;
        fputs("{\"synthetic_stderr\":\"", stdout);
        for(size_t i=0;i<limit;i++) {
            unsigned char c=prefix[i];
            if(c=='"' || c=='\\') putchar('\\');
            putchar(c>=32 && c<127 ? c : ' ');
        }
        puts("\"}");
    }
    return rc;
}
