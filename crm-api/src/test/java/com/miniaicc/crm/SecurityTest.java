package com.miniaicc.crm;

import com.miniaicc.crm.config.SecurityConfig;
import com.miniaicc.crm.controller.CtiCrmController;
import com.miniaicc.crm.service.AiAgentService;
import com.miniaicc.crm.service.RecordingCryptoService;
import com.miniaicc.crm.service.StranglerBillingService;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.WebMvcTest;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.test.mock.mockito.MockBean;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.TestPropertySource;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;

import java.util.Map;

import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

/** 누가 무엇을 할 수 있는가, 그리고 수행자 이름을 요청으로 속일 수 없는가 */
@WebMvcTest(CtiCrmController.class)
@Import({SecurityConfig.class, SecurityTest.Beans.class})
@TestPropertySource(properties = {
        "aicc.auth.password-agent=agent-pw-0123456789", "aicc.auth.password-qa=qa-pw-0123456789012",
        "aicc.auth.password-ops=ops-pw-012345678901", "aicc.auth.token-stt=stt-token-0123456789",
        "aicc.auth.token-bot=bot-token-0123456789", "aicc.auth.token-ops=ops-token-0123456789"})
class SecurityTest {
    @TestConfiguration
    static class Beans {
        @Bean MeterRegistry registry() { return new SimpleMeterRegistry(); }
    }

    @Autowired MockMvc mvc;
    @MockBean JdbcTemplate jdbc;
    @MockBean StranglerBillingService billing;
    @MockBean AiAgentService ai;
    @MockBean RecordingCryptoService crypto;

    private static MockHttpServletRequestBuilder json(MockHttpServletRequestBuilder b, String body) {
        return b.contentType(MediaType.APPLICATION_JSON).content(body);
    }

    private static MockHttpServletRequestBuilder token(MockHttpServletRequestBuilder b, String t) {
        return b.header("Authorization", "Bearer " + t);
    }

    @Test
    void anonymousIsRejected() throws Exception {
        for (String p : new String[]{"/api/crm/calls", "/api/crm/customer/01012340001", "/api/crm/audit-logs",
                "/api/cti/agents", "/api/recordings/x/play?actor=qa_supervisor"}) {
            mvc.perform(get(p)).andExpect(status().isUnauthorized());
        }
        mvc.perform(json(post("/api/cti/call-end").with(csrf()), "{}")).andExpect(status().isUnauthorized());
        mvc.perform(token(get("/api/crm/calls"), "wrong-token")).andExpect(status().isUnauthorized());
    }

    @Test
    void loginWithRealPassword() throws Exception {
        mvc.perform(post("/login").with(csrf()).param("username", "agent1").param("password", "agent-pw-0123456789"))
                .andExpect(status().isNoContent());
        mvc.perform(post("/login").with(csrf()).param("username", "qa_supervisor").param("password", "agent-pw-0123456789"))
                .andExpect(status().isUnauthorized());
    }

    @Test
    void actorComesFromLoginNotFromRequest() throws Exception {
        when(crypto.authorize("c1", "ops_admin")).thenReturn(false);
        mvc.perform(get("/api/recordings/c1/play?actor=qa_supervisor").with(user("ops_admin").roles("OPS")))
                .andExpect(status().isForbidden());
        verify(crypto).authorize("c1", "ops_admin");

        when(billing.updateCard(any(), any(), any(), any())).thenReturn(Map.of("ok", true));
        mvc.perform(json(token(post("/api/crm/customer/010/card"), "bot-token-0123456789"),
                "{\"cardNumber\":\"5123456789012345\",\"actor\":\"agent1\"}")).andExpect(status().isOk());
        verify(billing).updateCard(eq("010"), any(), any(), eq("voicebot"));
    }

    @Test
    void rolesAreSeparated() throws Exception {
        String mode = "{\"mode\":\"NEXTGEN\",\"force\":true}";
        mvc.perform(json(post("/api/crm/mode").with(csrf()).with(user("agent1").roles("AGENT")), mode)).andExpect(status().isForbidden());
        mvc.perform(json(token(post("/api/crm/mode"), "bot-token-0123456789"), mode)).andExpect(status().isForbidden());
        mvc.perform(token(get("/api/crm/calls"), "stt-token-0123456789")).andExpect(status().isForbidden());   // STT 는 보내기만
        verify(billing, never()).setMode(any(), any(), anyBoolean());

        when(billing.setMode(any(), any(), anyBoolean())).thenReturn(Map.of("changed", true));
        mvc.perform(json(token(post("/api/crm/mode"), "ops-token-0123456789"), mode)).andExpect(status().isOk());
        verify(billing).setMode("NEXTGEN", "ops_batch", true);
    }

    @Test
    void browserPostNeedsCsrfToken() throws Exception {
        mvc.perform(post("/api/crm/reconcile?fix=true").with(user("ops_admin").roles("OPS"))).andExpect(status().isForbidden());
        verify(billing, never()).reconcile(anyBoolean(), any());
    }

    @Test
    void callEndRejectsPathOutsideRecordings() throws Exception {
        when(crypto.safePath("/proc/self/environ")).thenThrow(new IllegalArgumentException("outside"));
        mvc.perform(json(token(post("/api/cti/call-end"), "stt-token-0123456789"),
                "{\"call_id\":\"c1\",\"recording\":\"/proc/self/environ\"}")).andExpect(status().isBadRequest());
        verify(jdbc, never()).update(contains("RECORDING_PATH"), any(Object[].class));
    }

    @Test
    void unknownPathIsDenied() throws Exception {
        mvc.perform(post("/api/new-endpoint").with(csrf()).with(user("ops_admin").roles("OPS"))).andExpect(status().isForbidden());
    }
}
