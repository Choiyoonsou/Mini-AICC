package com.miniaicc.crm;

import com.miniaicc.crm.service.AiAgentService;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;

import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

class AiAgentServiceTest {

    @Test
    void classifiesRoamingAndCardIntents() {
        AiAgentService ai = new AiAgentService("", "llama3.2", 1000, new SimpleMeterRegistry());
        Map<String, Object> r1 = ai.analyzeUtterance("customer", "일본 출장 갔을 때 로밍 요금이 많이 나왔어요");
        assertEquals("해외로밍_요금문의", r1.get("intent"));

        Map<String, Object> r2 = ai.analyzeUtterance("customer", "자동이체 카드를 바꾸고 싶은데요");
        assertEquals("자동이체_카드변경", r2.get("intent"));

        String summary = ai.summarizeCall(List.of("요금이 많이 나왔어요", "자동이체 카드 변경 원해요"), "자동이체_카드변경");
        assertTrue(summary.contains("로밍"));
        assertTrue(summary.contains("카드"));
    }
}
