#include <net/if.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

typedef struct AvahiClient AvahiClient;
typedef struct AvahiSimplePoll AvahiSimplePoll;
typedef struct AvahiPoll AvahiPoll;
typedef struct AvahiEntryGroup AvahiEntryGroup;
extern AvahiSimplePoll *avahi_simple_poll_new(void);
extern const AvahiPoll *avahi_simple_poll_get(AvahiSimplePoll *);
extern int avahi_simple_poll_loop(AvahiSimplePoll *);
extern void avahi_simple_poll_quit(AvahiSimplePoll *);
extern void avahi_simple_poll_free(AvahiSimplePoll *);
extern AvahiClient *avahi_client_new(const AvahiPoll *, int, void *, void *, int *);
extern void avahi_client_free(AvahiClient *);
extern AvahiEntryGroup *avahi_entry_group_new(AvahiClient *, void (*)(AvahiEntryGroup *, int, void *), void *);
extern int avahi_entry_group_add_service(AvahiEntryGroup *, int, int, unsigned int, const char *, const char *, const char *, const char *, uint16_t, ...);
extern int avahi_entry_group_add_address(AvahiEntryGroup *, int, int, unsigned int, const char *, const void *);
extern int avahi_entry_group_commit(AvahiEntryGroup *);
extern void *avahi_address_parse(const char *, int, void *);
extern const char *avahi_strerror(int);

enum { IPV4 = 0, NO_REVERSE = 16, ESTABLISHED = 2, COLLISION = 3, FAILURE = 4 };
static int established;
static void state_changed(AvahiEntryGroup *group, int state, void *data) {
    (void)group;
    if (state == ESTABLISHED) {
        established = 1;
        fprintf(stderr, "Mac output discovered on NAS-only interface\n");
    }
    if (state == COLLISION || state == FAILURE) {
        established = 0;
        avahi_simple_poll_quit(data);
    }
}

int main(int argc, char **argv) {
    if (argc != 3) {
        fprintf(stderr, "Usage: %s interface mac-ip\n", argv[0]);
        return 1;
    }
    int interface = if_nametoindex(argv[1]);
    union { uint64_t align; char bytes[32]; } address;
    if (!interface || !avahi_address_parse(argv[2], IPV4, &address)) return 1;
    AvahiSimplePoll *poll = avahi_simple_poll_new();
    if (!poll) return 1;
    int error = 0;
    AvahiClient *client = avahi_client_new(avahi_simple_poll_get(poll), 0, NULL, NULL, &error);
    if (!client) {
        fprintf(stderr, "%s\n", avahi_strerror(error));
        return 1;
    }
    AvahiEntryGroup *group = avahi_entry_group_new(client, state_changed, poll);
    if (!group) return 1;
    const char *host = "fnos-mac-output.local";
    error = avahi_entry_group_add_address(group, interface, IPV4, NO_REVERSE, host, &address);
    if (error >= 0)
        error = avahi_entry_group_add_service(group, interface, IPV4, 0,
            "020000000001@Mac 本机音箱", "_raop._tcp", NULL, host, 5002,
            "sf=0x4", "fv=76400.10", "am=ShairportSync", "vs=105.1", "tp=TCP,UDP",
            "vn=65537", "ss=16", "sr=44100", "da=true", "sv=false", "et=0,1", "ek=1",
            "cn=0,1", "ch=2", "txtvers=1", "pw=false", "md=0,2", NULL);
    if (error >= 0) error = avahi_entry_group_commit(group);
    if (error < 0) fprintf(stderr, "%s\n", avahi_strerror(error));
    else avahi_simple_poll_loop(poll);
    avahi_client_free(client);
    avahi_simple_poll_free(poll);
    return error < 0 || !established;
}
