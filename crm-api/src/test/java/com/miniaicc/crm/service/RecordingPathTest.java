package com.miniaicc.crm.service;

import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.jdbc.core.JdbcTemplate;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Base64;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.mock;

class RecordingPathTest {
    @TempDir Path tmp;
    Path base;
    RecordingCryptoService svc;

    @BeforeEach
    void setUp() throws Exception {
        base = Files.createDirectories(tmp.resolve("recordings"));
        svc = new RecordingCryptoService(Base64.getEncoder().encodeToString(new byte[32]), "k1", true,
                base.toString(), "agent1", mock(JdbcTemplate.class), new SimpleMeterRegistry());
    }

    @Test
    void encryptThenPlay() throws Exception {
        Path wav = Files.write(base.resolve("a.wav"), new byte[]{1, 2, 3});
        Path enc = svc.encryptRecording("c1", wav.toString(), "system-auto");
        assertFalse(Files.exists(wav));
        assertArrayEquals(new byte[]{1, 2, 3}, svc.decryptRecording("c1", enc.toString(), "agent1"));
    }

    @Test
    void rejectsOutsidePaths() throws Exception {
        Path secret = Files.writeString(tmp.resolve("secret.wav"), "key");
        Files.createSymbolicLink(base.resolve("link.wav"), secret);
        for (String p : new String[]{"/proc/self/environ", "/etc/passwd", secret.toString(), base + "/../secret.wav",
                base + "-evil/a.wav", base + "/note.txt", base + "/link.wav", "a.wav", "x\0.wav"}) {
            assertThrows(IllegalArgumentException.class, () -> svc.safePath(p), p);
            assertThrows(IllegalArgumentException.class, () -> svc.decryptRecording("c1", p, "agent1"), p);
        }
    }
}
