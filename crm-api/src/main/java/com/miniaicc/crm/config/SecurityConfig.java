package com.miniaicc.crm.config;

import jakarta.servlet.DispatcherType;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.HttpMethod;
import org.springframework.http.HttpStatus;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.core.authority.AuthorityUtils;
import org.springframework.security.core.context.SecurityContext;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.core.userdetails.User;
import org.springframework.security.core.userdetails.UserDetails;
import org.springframework.security.core.userdetails.UserDetailsService;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.security.provisioning.InMemoryUserDetailsManager;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.authentication.HttpStatusEntryPoint;
import org.springframework.security.web.authentication.UsernamePasswordAuthenticationFilter;
import org.springframework.security.web.csrf.CookieCsrfTokenRepository;
import org.springframework.security.web.csrf.CsrfTokenRequestAttributeHandler;
import org.springframework.web.filter.OncePerRequestFilter;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.List;

/**
 * 인증·권한. 수행자(actor)는 요청 본문이 아니라 여기서 확인된 사용자 이름만 쓴다.
 *
 *  사람     : 로그인 세션 + CSRF 토큰   agent1(AGENT) / qa_supervisor(QA) / ops_admin(OPS)
 *  시스템   : Authorization: Bearer     stt(WEBHOOK) / voicebot(WEBHOOK, BOT) / ops_batch(WEBHOOK, OPS)
 *
 * 목록에 없는 경로는 거부한다 (anyRequest().denyAll()): 새 API 를 추가하고 권한을 빠뜨려도 열리지 않는다.
 */
@Configuration
public class SecurityConfig {
    private static final int MIN_SECRET = 16;

    private record ServiceAccount(String name, byte[] token, String[] roles) {}

    /** 짧거나 빈 비밀값이면 기동 실패 (약한 값으로 조용히 동작하지 않게) */
    private static String strong(String name, String v) {
        if (v == null || v.length() < MIN_SECRET) {
            throw new IllegalStateException(name + " must be at least " + MIN_SECRET + " characters");
        }
        return v;
    }

    @Bean
    PasswordEncoder passwordEncoder() {
        return new BCryptPasswordEncoder();
    }

    @Bean
    UserDetailsService users(PasswordEncoder enc,
                             @Value("${aicc.auth.password-agent}") String agent,
                             @Value("${aicc.auth.password-qa}") String qa,
                             @Value("${aicc.auth.password-ops}") String ops) {
        return new InMemoryUserDetailsManager(
                user(enc, "agent1", agent, "AGENT"),
                user(enc, "qa_supervisor", qa, "QA"),
                user(enc, "ops_admin", ops, "OPS"));
    }

    private static UserDetails user(PasswordEncoder enc, String name, String pw, String role) {
        return User.withUsername(name).password(enc.encode(strong(name + " password", pw))).roles(role).build();
    }

    @Bean
    SecurityFilterChain security(HttpSecurity http,
                                 @Value("${aicc.auth.token-stt}") String stt,
                                 @Value("${aicc.auth.token-bot}") String bot,
                                 @Value("${aicc.auth.token-ops}") String ops,
                                 @Value("${aicc.auth.frame-ancestors}") String frameAncestors) throws Exception {
        List<ServiceAccount> services = List.of(
                service("stt", stt, "ROLE_WEBHOOK"),
                service("voicebot", bot, "ROLE_WEBHOOK", "ROLE_BOT"),
                service("ops_batch", ops, "ROLE_WEBHOOK", "ROLE_OPS"));

        CsrfTokenRequestAttributeHandler csrf = new CsrfTokenRequestAttributeHandler();
        csrf.setCsrfRequestAttributeName(null);          // 첫 응답부터 XSRF-TOKEN 쿠키를 내려 화면이 바로 쓸 수 있게

        http
            .authorizeHttpRequests(a -> a
                .dispatcherTypeMatchers(DispatcherType.ERROR).permitAll()
                .requestMatchers(HttpMethod.GET, "/", "/index.html", "/actuator/**").permitAll()
                .requestMatchers(HttpMethod.POST, "/api/cti/call-start", "/api/cti/utterance", "/api/cti/call-end",
                        "/api/cti/bot-result", "/api/cti/recording-encrypt").hasRole("WEBHOOK")
                .requestMatchers(HttpMethod.POST, "/api/cti/acd/assign").hasAnyRole("BOT", "OPS")
                .requestMatchers(HttpMethod.POST, "/api/cti/agents/*/state").hasAnyRole("AGENT", "OPS")
                .requestMatchers(HttpMethod.POST, "/api/crm/mode", "/api/crm/reconcile").hasRole("OPS")
                .requestMatchers(HttpMethod.POST, "/api/crm/customer/*/card").hasAnyRole("AGENT", "BOT")
                .requestMatchers(HttpMethod.POST, "/api/crm/customer/*/verify").hasRole("BOT")
                .requestMatchers(HttpMethod.GET, "/api/crm/customer/*").hasAnyRole("AGENT", "QA", "OPS", "BOT")
                .requestMatchers(HttpMethod.GET, "/api/**").hasAnyRole("AGENT", "QA", "OPS")
                .anyRequest().denyAll())
            .addFilterBefore(new ServiceTokenFilter(services), UsernamePasswordAuthenticationFilter.class)
            // 토큰 요청은 CSRF 제외: 다른 사이트가 Authorization 헤더를 붙일 수 없다
            .csrf(c -> c.csrfTokenRepository(CookieCsrfTokenRepository.withHttpOnlyFalse())
                    .csrfTokenRequestHandler(csrf)
                    .ignoringRequestMatchers(r -> bearer(r) != null))
            .formLogin(f -> f.loginPage("/index.html").loginProcessingUrl("/login")
                    .successHandler((q, r, x) -> r.setStatus(204))
                    .failureHandler((q, r, x) -> r.setStatus(401)).permitAll())
            .logout(l -> l.logoutUrl("/logout").logoutSuccessHandler((q, r, x) -> r.setStatus(204)))
            .exceptionHandling(e -> e.authenticationEntryPoint(new HttpStatusEntryPoint(HttpStatus.UNAUTHORIZED)))
            // 통합 화면(8110, 8000)만 iframe 으로 넣을 수 있다
            .headers(h -> h.frameOptions(f -> f.disable())
                    .contentSecurityPolicy(p -> p.policyDirectives("frame-ancestors " + frameAncestors)));
        return http.build();
    }

    private static ServiceAccount service(String name, String token, String... roles) {
        return new ServiceAccount(name, strong(name + " token", token).getBytes(StandardCharsets.UTF_8), roles);
    }

    private static String bearer(HttpServletRequest req) {
        String h = req.getHeader("Authorization");
        return h != null && h.startsWith("Bearer ") ? h.substring(7) : null;
    }

    private static class ServiceTokenFilter extends OncePerRequestFilter {
        private final List<ServiceAccount> services;

        ServiceTokenFilter(List<ServiceAccount> services) {
            this.services = services;
        }

        @Override
        protected void doFilterInternal(HttpServletRequest req, HttpServletResponse res, FilterChain chain)
                throws ServletException, IOException {
            String token = bearer(req);
            if (token != null) {
                ServiceAccount hit = null;
                byte[] given = token.getBytes(StandardCharsets.UTF_8);
                for (ServiceAccount s : services) {
                    if (MessageDigest.isEqual(s.token(), given)) hit = s;      // 비교 시간으로 토큰을 추측하지 못하게
                }
                if (hit == null) {
                    res.setStatus(401);
                    return;
                }
                SecurityContext ctx = SecurityContextHolder.createEmptyContext();
                ctx.setAuthentication(UsernamePasswordAuthenticationToken.authenticated(
                        hit.name(), null, AuthorityUtils.createAuthorityList(hit.roles())));
                SecurityContextHolder.setContext(ctx);
            }
            chain.doFilter(req, res);
        }
    }
}
