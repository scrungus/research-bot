/* Fixed credential-free MCP stdio transport to the in-pod synthetic editor. */
#include <arpa/inet.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
int main(void) {
    int sock = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in addr = {.sin_family=AF_INET, .sin_port=htons(8788),
                               .sin_addr.s_addr=htonl(INADDR_LOOPBACK)};
    if (sock<0 || connect(sock,(struct sockaddr *)&addr,sizeof(addr))) return 1;
    FILE *in=fdopen(sock,"r"), *out=fdopen(dup(sock),"w");
    if (!in || !out) return 1;
    char line[8193];
    while(fgets(line,sizeof line,stdin)) {
        if (!strchr(line,'\n') || fputs(line,out)<0 || fflush(out)) return 1;
        if (!fgets(line,sizeof line,in) || !strchr(line,'\n')) return 1;
        if (line[0]!='\n' && (fputs(line,stdout)<0 || fflush(stdout))) return 1;
    }
    return ferror(stdin)!=0;
}
