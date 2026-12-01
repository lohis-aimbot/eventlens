#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <stddef.h>
#include <sys/socket.h>

typedef int (*socket_fn_t)(int, int, int);

int socket(int domain, int type, int protocol) {
    static socket_fn_t real_socket = NULL;
    socket_fn_t fn = __atomic_load_n(&real_socket, __ATOMIC_ACQUIRE);
    if (fn == NULL) {
        union {
            void *ptr;
            socket_fn_t fn;
        } sym;
        sym.ptr = dlsym(RTLD_NEXT, "socket");
        fn = sym.fn;
        if (fn == NULL) {
            errno = ENOSYS;
            return -1;
        }
        __atomic_store_n(&real_socket, fn, __ATOMIC_RELEASE);
    }

    int fd = fn(domain, type, protocol);
    int base_type = type & ~(SOCK_NONBLOCK | SOCK_CLOEXEC);
    if (fd >= 0 && (domain == AF_INET || domain == AF_INET6) && base_type == SOCK_STREAM) {
        int saved_errno = errno;
        int on = 1;
        int idle = 15;
        int intvl = 5;
        int cnt = 3;
        (void)setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &on, sizeof(on));
        (void)setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
        (void)setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof(intvl));
        (void)setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &cnt, sizeof(cnt));
#ifdef TCP_USER_TIMEOUT
        int user_timeout_ms = 25000;
        (void)setsockopt(
            fd, IPPROTO_TCP, TCP_USER_TIMEOUT, &user_timeout_ms, sizeof(user_timeout_ms)
        );
#endif
        errno = saved_errno;
    }
    return fd;
}
