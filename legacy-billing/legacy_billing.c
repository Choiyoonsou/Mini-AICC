/*
 * mini_AICC Legacy Billing Daemon (C / Proframe-style Fixed-Length TCP Server)
 *
 * 통신사 기존 영업전산망(C + Proframe + TCP 고정길이 전문)을 축소 재현한 데몬.
 * - Multi-threaded POSIX socket server (TCP :7000)
 * - Fixed-length 128-byte telecom telegram protocol:
 *     [0..7]   TR_CODE  (8B, space-padded: "INQ_CUST", "UPD_CARD", "HEALTH  ")
 *     [8..23]  PHONE    (16B, space-padded: e.g. "01012345678     ")
 *     [24..47] CALL_ID  (24B, space-padded: trace correlation key)
 *     [48..127] PAYLOAD (80B, space-padded)
 * - Response: 256-byte fixed-length telegram
 *     [0..3]   RES_CODE (4B: "0000"=OK, "4004"=NOT_FOUND, "4000"=BAD_REQ, "5030"=BUSY)
 *     [4..11]  TR_CODE  (8B)
 *     [12..35] CALL_ID  (24B)
 *     [36..255] BODY    (220B, pipe-delimited fixed fields)
 * - Metrics socket (TCP :7001) exposes Prometheus text metrics for Observability
 *
 * 운영 보강 (Day 5):
 * - SIGTERM: sigaction(SA_RESTART 없음) -> accept 가 EINTR 로 깨어나 정상 종료 (docker stop 10초 대기 제거)
 * - 동시 접속 상한 MAX_CONN: 초과 시 스레드를 만들지 않고 5030(BUSY) 전문 즉시 응답 -> 스레드 폭주 방지
 * - 메트릭 포트 recv 타임아웃: 요청 없이 붙어만 있는 연결이 수집을 막지 못하게
 * - LEGACY_DELAY_MS: 레거시 업무 처리시간 모사 (기본 20ms)
 * - 원장 영속화: 고정길이 레코드 파일(DATA_FILE, 레코드당 160B). 메모리만 쓰면 재기동 시 카드 변경분이 사라짐.
 *   갱신 시 임시파일 기록 -> fsync -> rename (원자적 교체: 쓰는 도중 죽어도 이전 파일 또는 새 파일 중 하나만 존재)
 */
#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>
#include <fcntl.h>

#define REQ_LEN 128
#define RES_LEN 256
#define MAX_CUSTOMERS 32

typedef struct {
    char phone[20];
    char name[32];
    char plan[40];
    int base_fee;
    int roaming_fee;
    char card_masked[24];
    char grade[12];
} CustomerRecord;

static void trim_field(const char *src, int len, char *dst, int dst_size);

static CustomerRecord g_customers[MAX_CUSTOMERS] = {
    {"01012340001", "김민수", "5GX 프라임 플러스", 89000, 32000, "1234-****-****-5678", "VIP"},
    {"01012340002", "이서연", "5GX 슬림",          55000,     0, "4532-****-****-1122", "GOLD"},
    {"01012340003", "박지훈", "T플랜 에센스",       69000, 11000, "5100-****-****-9988", "SILVER"},
    {"01012345678", "홍길동", "5GX 프라임",        89000, 32000, "9410-****-****-3456", "VIP"},
};
static int g_customer_count = 4;
static char g_data_file[256] = "/data/customer.dat";

/* 레코드 레이아웃 (160B, 공백 패딩, 개행 종단): PHONE(20) NAME(32) PLAN(40) BASE(10) ROAMING(10) CARD(24) GRADE(12) FILLER(11) \n */
#define REC_LEN 160

static void rec_field(char *dst, const char *src, int len) {
    int n = (int)strlen(src);
    if (n > len) n = len;
    memcpy(dst, src, (size_t)n);
}

static int save_customers(void) {   /* g_db_lock 보유 상태에서 호출 */
    char tmp[300];
    snprintf(tmp, sizeof(tmp), "%s.tmp", g_data_file);
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd < 0) { perror("save open"); return -1; }
    for (int i = 0; i < g_customer_count; i++) {
        char rec[REC_LEN], num[16];
        memset(rec, ' ', REC_LEN);
        CustomerRecord *c = &g_customers[i];
        rec_field(rec + 0, c->phone, 20);
        rec_field(rec + 20, c->name, 32);
        rec_field(rec + 52, c->plan, 40);
        snprintf(num, sizeof(num), "%d", c->base_fee);    rec_field(rec + 92, num, 10);
        snprintf(num, sizeof(num), "%d", c->roaming_fee); rec_field(rec + 102, num, 10);
        rec_field(rec + 112, c->card_masked, 24);
        rec_field(rec + 136, c->grade, 12);
        rec[REC_LEN - 1] = '\n';
        if (write(fd, rec, REC_LEN) != REC_LEN) { perror("save write"); close(fd); return -1; }
    }
    if (fsync(fd) < 0) perror("fsync");
    close(fd);
    if (rename(tmp, g_data_file) < 0) { perror("rename"); return -1; }
    return 0;
}

static void load_customers(void) {
    FILE *f = fopen(g_data_file, "rb");
    if (!f) {   /* 최초 기동: 초기 데이터로 파일 생성 */
        /* 생성 실패(디렉터리 없음/권한)를 무시하면 조회는 메모리로 되지만 갱신(UPD_CARD)만 전부 실패하는
         * '반쯤 살아있는' 상태가 된다 -> 기동 단계에서 바로 죽여 오케스트레이터/운영자가 즉시 알게 한다 */
        if (save_customers() < 0) {
            fprintf(stderr, "{\"service\":\"legacy-billing\",\"event\":\"datafile_create_failed\",\"path\":\"%s\"}\n", g_data_file);
            exit(1);
        }
        fprintf(stdout, "{\"service\":\"legacy-billing\",\"event\":\"datafile_created\",\"records\":%d}\n", g_customer_count);
        return;
    }
    char rec[REC_LEN];
    int n = 0;
    while (n < MAX_CUSTOMERS && fread(rec, 1, REC_LEN, f) == REC_LEN) {
        CustomerRecord *c = &g_customers[n];
        char num[16];
        trim_field(rec + 0, 20, c->phone, sizeof(c->phone));
        trim_field(rec + 20, 32, c->name, sizeof(c->name));
        trim_field(rec + 52, 40, c->plan, sizeof(c->plan));
        trim_field(rec + 92, 10, num, sizeof(num));  c->base_fee = atoi(num);
        trim_field(rec + 102, 10, num, sizeof(num)); c->roaming_fee = atoi(num);
        trim_field(rec + 112, 24, c->card_masked, sizeof(c->card_masked));
        trim_field(rec + 136, 12, c->grade, sizeof(c->grade));
        n++;
    }
    fclose(f);
    g_customer_count = n;
    fprintf(stdout, "{\"service\":\"legacy-billing\",\"event\":\"datafile_loaded\",\"records\":%d}\n", n);
}

static pthread_mutex_t g_db_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_stat_lock = PTHREAD_MUTEX_INITIALIZER;

static unsigned long g_req_total = 0;
static unsigned long g_req_inq = 0;
static unsigned long g_req_upd = 0;
static unsigned long g_req_err = 0;
static double g_latency_ms_sum = 0.0;
static volatile sig_atomic_t g_running = 1;
static int g_max_conn = 64;
static int g_delay_ms = 20;
static int g_active_conn = 0;
static unsigned long g_busy_total = 0;

static void handle_sig(int sig) {
    (void)sig;
    g_running = 0;
}

static void trim_field(const char *src, int len, char *dst, int dst_size) {
    int n = len < dst_size - 1 ? len : dst_size - 1;
    memcpy(dst, src, (size_t)n);
    dst[n] = '\0';
    while (n > 0 && (dst[n - 1] == ' ' || dst[n - 1] == '\r' || dst[n - 1] == '\n' || dst[n - 1] == '\0')) {
        dst[--n] = '\0';
    }
}

static void mask_card(const char *raw, char *out, size_t out_sz) {
    char digits[32];
    int d = 0;
    for (size_t i = 0; raw[i] && d < 31; i++) {
        if (raw[i] >= '0' && raw[i] <= '9') digits[d++] = raw[i];
    }
    digits[d] = '\0';
    if (d >= 8) {
        snprintf(out, out_sz, "%.4s-****-****-%s", digits, digits + (d - 4));
    } else {
        snprintf(out, out_sz, "****-****-****-****");
    }
}

static int read_exact(int fd, char *buf, size_t len) {
    size_t got = 0;
    while (got < len) {
        ssize_t r = recv(fd, buf + got, len - got, 0);
        if (r == 0) return 0;
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        got += (size_t)r;
    }
    return 1;
}

static void write_all(int fd, const char *buf, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t w = send(fd, buf + sent, len - sent, 0);
        if (w <= 0) {
            if (w < 0 && errno == EINTR) continue;
            break;
        }
        sent += (size_t)w;
    }
}

static double now_ms(void) {
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return tv.tv_sec * 1000.0 + tv.tv_usec / 1000.0;
}

static void log_json(const char *tr_code, const char *call_id, const char *res_code, double elapsed_ms) {
    time_t t = time(NULL);
    struct tm tm_buf;
    localtime_r(&t, &tm_buf);
    char ts[32];
    strftime(ts, sizeof(ts), "%Y-%m-%dT%H:%M:%S%z", &tm_buf);
    fprintf(stdout,
            "{\"ts\":\"%s\",\"service\":\"legacy-billing\",\"lang\":\"C\","
            "\"tr_code\":\"%s\",\"call_id\":\"%s\",\"res_code\":\"%s\",\"latency_ms\":%.2f}\n",
            ts, tr_code, call_id, res_code, elapsed_ms);
    fflush(stdout);
}

static CustomerRecord *find_or_default_customer(const char *phone) {
    for (int i = 0; i < g_customer_count; i++) {
        if (strcmp(g_customers[i].phone, phone) == 0) return &g_customers[i];
    }
    /* SIPp 동적 발신번호(0101234...)는 데모용 기본 고객 레코드로 매핑 */
    if (strncmp(phone, "0101234", 7) == 0) {
        return &g_customers[0];
    }
    return NULL;
}

static void process_telegram(const char *req, char *res) {
    double t0 = now_ms();
    char tr_code[16], phone[24], call_id[32], payload[96];
    trim_field(req + 0, 8, tr_code, sizeof(tr_code));
    trim_field(req + 8, 16, phone, sizeof(phone));
    trim_field(req + 24, 24, call_id, sizeof(call_id));
    trim_field(req + 48, 80, payload, sizeof(payload));

    char res_code[8] = "0000";
    char body[221];
    memset(body, 0, sizeof(body));

    if (g_delay_ms > 0 && strcmp(tr_code, "HEALTH") != 0) {
        struct timespec d = {.tv_sec = g_delay_ms / 1000, .tv_nsec = (long)(g_delay_ms % 1000) * 1000000L};
        nanosleep(&d, NULL);        /* 레거시 업무 처리 지연 모사 (락 밖에서) */
    }

    if (strcmp(tr_code, "HEALTH") == 0) {
        snprintf(body, sizeof(body), "STATUS=OK|ENGINE=PROFRAME_SIM_C|CUSTOMERS=%d", g_customer_count);
    } else if (strcmp(tr_code, "INQ_CUST") == 0) {
        pthread_mutex_lock(&g_db_lock);
        CustomerRecord *c = find_or_default_customer(phone);
        if (c) {
            snprintf(body, sizeof(body),
                     "PHONE=%s|NAME=%s|GRADE=%s|PLAN=%s|BASE=%d|ROAMING=%d|TOTAL=%d|CARD=%s",
                     c->phone, c->name, c->grade, c->plan,
                     c->base_fee, c->roaming_fee, c->base_fee + c->roaming_fee, c->card_masked);
        } else {
            strcpy(res_code, "4004");
            snprintf(body, sizeof(body), "ERR=CUSTOMER_NOT_FOUND|PHONE=%s", phone);
        }
        pthread_mutex_unlock(&g_db_lock);
    } else if (strcmp(tr_code, "UPD_CARD") == 0) {
        pthread_mutex_lock(&g_db_lock);
        CustomerRecord *c = find_or_default_customer(phone);
        if (c && strlen(payload) >= 8) {
            char before[24];
            memcpy(before, c->card_masked, sizeof(before));
            mask_card(payload, c->card_masked, sizeof(c->card_masked));
            if (save_customers() == 0) {
                snprintf(body, sizeof(body), "PHONE=%s|CARD=%s|RESULT=UPDATED", c->phone, c->card_masked);
            } else {   /* 원장 파일 반영 실패 = 처리 실패. 메모리도 원복 (메모리/파일 불일치 방지) */
                memcpy(c->card_masked, before, sizeof(before));
                strcpy(res_code, "5001");
                snprintf(body, sizeof(body), "ERR=DATAFILE_WRITE_FAILED");
            }
        } else {
            strcpy(res_code, "4000");
            snprintf(body, sizeof(body), "ERR=INVALID_CARD_OR_CUSTOMER");
        }
        pthread_mutex_unlock(&g_db_lock);
    } else {
        strcpy(res_code, "4000");
        snprintf(body, sizeof(body), "ERR=UNKNOWN_TR_CODE|TR=%s", tr_code);
    }

    memset(res, ' ', RES_LEN);
    memcpy(res + 0, res_code, strlen(res_code) < 4 ? strlen(res_code) : 4);
    memcpy(res + 4, tr_code, strlen(tr_code) < 8 ? strlen(tr_code) : 8);
    memcpy(res + 12, call_id, strlen(call_id) < 24 ? strlen(call_id) : 24);
    size_t blen = strlen(body);
    if (blen > 220) blen = 220;
    memcpy(res + 36, body, blen);

    double elapsed = now_ms() - t0;
    pthread_mutex_lock(&g_stat_lock);
    g_req_total++;
    if (strcmp(tr_code, "INQ_CUST") == 0) g_req_inq++;
    else if (strcmp(tr_code, "UPD_CARD") == 0) g_req_upd++;
    if (strcmp(res_code, "0000") != 0) g_req_err++;
    g_latency_ms_sum += elapsed;
    pthread_mutex_unlock(&g_stat_lock);

    log_json(tr_code, call_id[0] ? call_id : "-", res_code, elapsed);
}

static void *client_worker(void *arg) {
    int cfd = *(int *)arg;
    free(arg);

    struct timeval tv = {.tv_sec = 5, .tv_usec = 0};
    setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    char req[REQ_LEN];
    char res[RES_LEN];
    while (read_exact(cfd, req, REQ_LEN) == 1) {
        process_telegram(req, res);
        write_all(cfd, res, RES_LEN);
    }
    close(cfd);
    pthread_mutex_lock(&g_stat_lock);
    g_active_conn--;
    pthread_mutex_unlock(&g_stat_lock);
    return NULL;
}

static void *metrics_server(void *arg) {
    int port = *(int *)arg;
    int sfd = socket(AF_INET, SOCK_STREAM, 0);
    int opt = 1;
    setsockopt(sfd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = INADDR_ANY;
    addr.sin_port = htons((uint16_t)port);

    if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(sfd, 16) < 0) {
        perror("metrics bind/listen");
        close(sfd);
        return NULL;
    }

    while (g_running) {
        int cfd = accept(sfd, NULL, NULL);
        if (cfd < 0) continue;
        struct timeval mtv = {.tv_sec = 2, .tv_usec = 0};
        setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &mtv, sizeof(mtv));
        setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &mtv, sizeof(mtv));
        char drain[512];
        (void)recv(cfd, drain, sizeof(drain), 0);

        pthread_mutex_lock(&g_stat_lock);
        unsigned long tot = g_req_total, inq = g_req_inq, upd = g_req_upd, err = g_req_err;
        unsigned long busy = g_busy_total;
        int active = g_active_conn;
        double lat = g_latency_ms_sum;
        pthread_mutex_unlock(&g_stat_lock);

        char body[2048];
        int blen = snprintf(body, sizeof(body),
            "# HELP aicc_legacy_c_requests_total C 레거시 전문 처리 건수\n"
            "# TYPE aicc_legacy_c_requests_total counter\n"
            "aicc_legacy_c_requests_total{tr=\"ALL\"} %lu\n"
            "aicc_legacy_c_requests_total{tr=\"INQ_CUST\"} %lu\n"
            "aicc_legacy_c_requests_total{tr=\"UPD_CARD\"} %lu\n"
            "# HELP aicc_legacy_c_errors_total C 레거시 오류 응답 건수\n"
            "# TYPE aicc_legacy_c_errors_total counter\n"
            "aicc_legacy_c_errors_total %lu\n"
            "# HELP aicc_legacy_c_latency_ms_sum C 레거시 누적 처리시간(ms)\n"
            "# TYPE aicc_legacy_c_latency_ms_sum counter\n"
            "aicc_legacy_c_latency_ms_sum %.2f\n"
            "# HELP aicc_legacy_c_up C 레거시 데몬 상태\n"
            "# TYPE aicc_legacy_c_up gauge\n"
            "aicc_legacy_c_up 1\n"
            "# HELP aicc_legacy_c_active_connections 현재 처리 중 연결 수\n"
            "# TYPE aicc_legacy_c_active_connections gauge\n"
            "aicc_legacy_c_active_connections %d\n"
            "# HELP aicc_legacy_c_max_connections 동시 연결 상한\n"
            "# TYPE aicc_legacy_c_max_connections gauge\n"
            "aicc_legacy_c_max_connections %d\n"
            "# HELP aicc_legacy_c_busy_rejects_total 상한 초과로 5030 응답한 연결 수\n"
            "# TYPE aicc_legacy_c_busy_rejects_total counter\n"
            "aicc_legacy_c_busy_rejects_total %lu\n",
            tot, inq, upd, err, lat, active, g_max_conn, busy);

        char resp[2400];
        int rlen = snprintf(resp, sizeof(resp),
            "HTTP/1.1 200 OK\r\nContent-Type: text/plain; version=0.0.4\r\n"
            "Content-Length: %d\r\nConnection: close\r\n\r\n%s", blen, body);
        write_all(cfd, resp, (size_t)rlen);
        close(cfd);
    }
    close(sfd);
    return NULL;
}

static void reply_busy(int cfd) {
    /* 상한 초과: 요청을 읽지 않고 BUSY 전문만 돌려준다 (클라이언트는 즉시 실패 -> 서킷브레이커 판단 근거) */
    char res[RES_LEN];
    memset(res, ' ', RES_LEN);
    memcpy(res, "5030", 4);
    memcpy(res + 4, "BUSY", 4);
    memcpy(res + 36, "ERR=MAX_CONN_EXCEEDED", 21);
    write_all(cfd, res, RES_LEN);
    close(cfd);
}

int main(void) {
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = handle_sig;          /* SA_RESTART 미설정 -> 블로킹 accept 가 EINTR 로 반환 */
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    if (getenv("MAX_CONN")) g_max_conn = atoi(getenv("MAX_CONN"));
    if (getenv("LEGACY_DELAY_MS")) g_delay_ms = atoi(getenv("LEGACY_DELAY_MS"));
    if (getenv("DATA_FILE")) snprintf(g_data_file, sizeof(g_data_file), "%s", getenv("DATA_FILE"));
    load_customers();

    int port = getenv("LEGACY_PORT") ? atoi(getenv("LEGACY_PORT")) : 7000;
    int mport = getenv("METRICS_PORT") ? atoi(getenv("METRICS_PORT")) : 7001;

    pthread_t mth;
    pthread_create(&mth, NULL, metrics_server, &mport);
    pthread_detach(mth);

    int sfd = socket(AF_INET, SOCK_STREAM, 0);
    int opt = 1;
    setsockopt(sfd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = INADDR_ANY;
    addr.sin_port = htons((uint16_t)port);

    if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        return 1;
    }
    if (listen(sfd, 64) < 0) {
        perror("listen");
        return 1;
    }

    fprintf(stdout,
            "{\"service\":\"legacy-billing\",\"event\":\"started\",\"tcp_port\":%d,\"metrics_port\":%d,"
            "\"max_conn\":%d,\"delay_ms\":%d}\n",
            port, mport, g_max_conn, g_delay_ms);
    fflush(stdout);

    while (g_running) {
        int cfd = accept(sfd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            break;
        }
        pthread_mutex_lock(&g_stat_lock);
        int over = g_active_conn >= g_max_conn;
        if (over) g_busy_total++; else g_active_conn++;
        pthread_mutex_unlock(&g_stat_lock);
        if (over) {
            reply_busy(cfd);
            continue;
        }
        int *pfd = malloc(sizeof(int));
        if (!pfd) {
            close(cfd);
            pthread_mutex_lock(&g_stat_lock);
            g_active_conn--;
            pthread_mutex_unlock(&g_stat_lock);
            continue;
        }
        *pfd = cfd;
        pthread_t th;
        if (pthread_create(&th, NULL, client_worker, pfd) == 0) {
            pthread_detach(th);
        } else {
            free(pfd);
            close(cfd);
            pthread_mutex_lock(&g_stat_lock);
            g_active_conn--;
            pthread_mutex_unlock(&g_stat_lock);
        }
    }

    close(sfd);
    fprintf(stdout, "{\"service\":\"legacy-billing\",\"event\":\"stopped\"}\n");
    fflush(stdout);
    return 0;
}
