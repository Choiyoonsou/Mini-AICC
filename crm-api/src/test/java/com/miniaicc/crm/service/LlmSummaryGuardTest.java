package com.miniaicc.crm.service;

import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

/** LLM 출력 검증 가드: 환각 금액 제거, 숫자열(PII) 재마스킹, 형식 불량 거부 */
class LlmSummaryGuardTest {
    private final SimpleMeterRegistry reg = new SimpleMeterRegistry();
    private final AiAgentService ai = new AiAgentService("", "qwen2.5:0.5b", 1000, reg);
    private static final String TRANSCRIPT = "상담원: 해외 데이터 로밍 요금이 3만 2000원 추가로 청구되었습니다.\n고객: 자동이체 카드를 바꾸고 싶어요.";

    @Test
    void keepsVerbatimAmountAndDropsHallucinated() {
        String out = ai.buildSummary("해외로밍_요금문의",
                "{\"inquiry\":\"로밍 요금 확인\",\"amounts\":[\"3만 2000원\",\"32000\",\"5만원\"],\"actions\":[\"카드 변경\"],\"followup\":null}",
                TRANSCRIPT);
        assertTrue(out.contains("32,000원"), out);
        assertFalse(out.contains("5만원") || out.contains("50,000"), "환각 금액");
        assertFalse(out.contains("후속"), "followup null 은 출력하지 않음");
        assertEquals(2.0, reg.counter("aicc_llm_hallucination_dropped_total").count());
    }

    @Test
    void masksDigitSequencesInLlmText() {
        String out = ai.buildSummary("자동이체_카드변경",
                "{\"inquiry\":\"카드 5123 4567 8901 2345 로 변경\",\"amounts\":[],\"actions\":[\"010-1234-5678 확인\"]}",
                TRANSCRIPT);
        assertFalse(out.matches(".*\\d{4}.*\\d{4}.*"), out);
        assertTrue(out.contains("***"));
    }

    @Test
    void dropsNonAmountWordsAndRejectsCopiedAgentLine() {
        String out = ai.buildSummary("x",
                "{\"inquiry\":\"로밍 요금 확인\",\"amounts\":[\"변경\",\"3만 2000원\"],\"actions\":[]}", TRANSCRIPT);
        assertFalse(out.contains("변경"), "숫자 없는 단어는 금액이 아니다 (전사에 있어도)");
        assertTrue(out.contains("32,000원"));
        assertThrows(AiAgentService.InvalidOutput.class, () -> ai.buildSummary("x",
                "{\"inquiry\":\"추가로 청구되었습니다\",\"amounts\":[]}", TRANSCRIPT));
    }

    @Test
    void normalizesKoreanAmountsAndCatchesDigitDrop() {
        assertEquals(java.util.List.of(32000L), AiAgentService.amountsIn("3만 2000원"));
        assertEquals(java.util.List.of(32000L), AiAgentService.amountsIn("3만 2천 원"));
        assertEquals(java.util.List.of(32000L), AiAgentService.amountsIn("32,000원"));
        assertEquals(java.util.List.of(5000L), AiAgentService.amountsIn("5천원"));
        String out = ai.buildSummary("x", "{\"inquiry\":\"로밍 요금\",\"amounts\":[\"32000원\",\"3200원\"]}", TRANSCRIPT);
        assertTrue(out.contains("32,000원"), "표기만 다른 같은 금액은 인정");
        assertFalse(out.contains("3,200원"), "자릿수 누락(0.5B 실측 환각)은 버림");
    }

    @Test
    void rejectsNonJsonOrEmpty() {
        assertThrows(AiAgentService.InvalidOutput.class, () -> ai.buildSummary("x", "요약: 좋음", TRANSCRIPT));
        assertThrows(AiAgentService.InvalidOutput.class, () -> ai.buildSummary("x", "{\"inquiry\":null}", TRANSCRIPT));
    }
}
