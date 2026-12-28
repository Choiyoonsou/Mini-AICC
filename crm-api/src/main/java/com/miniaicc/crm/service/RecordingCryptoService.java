package com.miniaicc.crm.service;

import io.micrometer.core.instrument.MeterRegistry;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;

import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Base64;
import java.util.Set;
import java.util.stream.Collectors;

/**
 * 녹취 컴플라이언스: AES-256-GCM 암호화 저장 + 권한 기반 복호화 청취 + Oracle 감사 로그.
 *
 * 파일 포맷 (.enc):  "AENC"(4) | ver(1) | keyIdLen(1) | keyId | IV(12) | ciphertext+tag(16)
 *  - keyId   : 키 로테이션 시 어떤 키로 암호화됐는지 식별 (재암호화 배치 대상 선별)
 *  - AAD     : call_id 를 인증 데이터로 묶음 -> 다른 통화의 .enc 로 바꿔치기하면 복호화 실패
 *  - 평문 WAV : 암호화 성공 후 삭제 (delete-plain=true) -> 디스크에 평문 녹취 미보관
 */
@Service
public class RecordingCryptoService {
    private static final Logger log = LoggerFactory.getLogger(RecordingCryptoService.class);
    private static final byte[] MAGIC = "AENC".getBytes(StandardCharsets.US_ASCII);
    private static final byte VERSION = 1;
    private static final int IV_LEN = 12;
    private static final int TAG_BITS = 128;

    private final SecretKeySpec keySpec;
    private final String keyId;
    private final boolean deletePlain;
    private final Path baseDir;
    private final Set<String> allowedActors;
    private final JdbcTemplate jdbc;
    private final MeterRegistry registry;
    private final SecureRandom random = new SecureRandom();

    public RecordingCryptoService(
            @Value("${aicc.recordings.aes-key-base64}") String keyBase64,
            @Value("${aicc.recordings.key-id:k1}") String keyId,
            @Value("${aicc.recordings.delete-plain:true}") boolean deletePlain,
            @Value("${aicc.recordings.dir:/recordings}") String dir,
            @Value("${aicc.recordings.allowed-actors:agent1,qa_supervisor}") String allowed,
            JdbcTemplate jdbc, MeterRegistry registry) {
        byte[] raw = Base64.getDecoder().decode(keyBase64.trim());
        if (raw.length != 32) {   // 잘라 쓰거나 0 패딩하지 않는다: 약한 키로 조용히 동작하는 것보다 기동 실패가 낫다
            throw new IllegalStateException("RECORDING_AES_KEY must be 32 bytes (base64), got " + raw.length);
        }
        this.keySpec = new SecretKeySpec(raw, "AES");
        this.keyId = keyId;
        this.deletePlain = deletePlain;
        this.baseDir = Path.of(dir).toAbsolutePath().normalize();
        this.allowedActors = Arrays.stream(allowed.split(",")).map(String::trim)
                .filter(s -> !s.isEmpty()).collect(Collectors.toUnmodifiableSet());
        this.jdbc = jdbc;
        this.registry = registry;
    }

    /**
     * 녹취 폴더 안의 .wav / .wav.enc 만 허용. 경로는 외부에서 들어오므로 저장할 때와 읽을 때 모두 확인한다.
     * '..' 뿐 아니라 심볼릭 링크로 폴더를 벗어나는 경우도 막는다.
     */
    public Path safePath(String raw) {
        try {
            Path p = Path.of(raw).normalize();
            boolean ok = p.startsWith(baseDir) && (raw.endsWith(".wav") || raw.endsWith(".wav.enc"));
            if (ok && Files.exists(p)) {
                ok = p.toRealPath().startsWith(baseDir.toRealPath());
            }
            if (ok) return p;
        } catch (java.nio.file.InvalidPathException | java.io.IOException e) {
            log.debug("recording path rejected", e);
        }
        throw new IllegalArgumentException("recording path outside " + baseDir);
    }

    public Path encryptRecording(String callId, String rawPath, String actor) throws Exception {
        Path wavPath = safePath(rawPath);
        if (!rawPath.endsWith(".wav")) {
            throw new IllegalArgumentException("not a plain wav");
        }
        if (!Files.exists(wavPath)) {
            throw new IllegalArgumentException("Recording file not found: " + wavPath);
        }
        byte[] plain = Files.readAllBytes(wavPath);
        byte[] iv = new byte[IV_LEN];
        random.nextBytes(iv);

        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, keySpec, new GCMParameterSpec(TAG_BITS, iv));
        cipher.updateAAD(callId.getBytes(StandardCharsets.UTF_8));
        byte[] enc = cipher.doFinal(plain);

        byte[] kid = keyId.getBytes(StandardCharsets.US_ASCII);
        ByteBuffer out = ByteBuffer.allocate(4 + 1 + 1 + kid.length + IV_LEN + enc.length);
        out.put(MAGIC).put(VERSION).put((byte) kid.length).put(kid).put(iv).put(enc);

        Path encPath = Path.of(wavPath + ".enc");
        Path tmp = Path.of(encPath + ".tmp");
        Files.write(tmp, out.array());
        Files.move(tmp, encPath, java.nio.file.StandardCopyOption.ATOMIC_MOVE);   // 반쯤 쓰인 .enc 방지
        if (deletePlain) {
            Files.delete(wavPath);
        }

        jdbc.update("UPDATE TB_CALL_HISTORY SET RECORDING_PATH = ?, ENCRYPTED_YN = 'Y' WHERE CALL_ID = ?",
                encPath.toString(), callId);
        audit(actor, "ENCRYPT_WAV", callId, "AES-256-GCM key=" + keyId + " " + out.capacity()
                + " bytes, plain_deleted=" + deletePlain);
        registry.counter("aicc_recording_encrypted_total").increment();
        return encPath;
    }

    /** 청취 권한 확인. 거부도 감사 대상이다 (누가 무엇을 시도했는가). */
    public boolean authorize(String callId, String actor) {
        boolean ok = actor != null && allowedActors.contains(actor);
        if (!ok) {
            audit(String.valueOf(actor), "PLAY_DENIED", callId, "actor not in allowed list");
            registry.counter("aicc_recording_access_denied_total").increment();
            log.warn("AUDIT recording playback DENIED call={} actor={}", callId, actor);
        }
        return ok;
    }

    public byte[] decryptRecording(String callId, String rawPath, String actor) throws Exception {
        Path path = safePath(rawPath);
        byte[] data;
        if (path.toString().endsWith(".enc")) {
            ByteBuffer in = ByteBuffer.wrap(Files.readAllBytes(path));
            byte[] magic = new byte[4];
            in.get(magic);
            if (!Arrays.equals(magic, MAGIC) || in.get() != VERSION) {
                throw new IllegalStateException("Unknown recording format: " + path.getFileName());
            }
            byte[] kid = new byte[in.get()];
            in.get(kid);
            String fileKeyId = new String(kid, StandardCharsets.US_ASCII);
            if (!fileKeyId.equals(keyId)) {
                throw new IllegalStateException("Key " + fileKeyId + " not loaded (current=" + keyId + ")");
            }
            byte[] iv = new byte[IV_LEN];
            in.get(iv);
            byte[] ct = new byte[in.remaining()];
            in.get(ct);

            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE, keySpec, new GCMParameterSpec(TAG_BITS, iv));
            cipher.updateAAD(callId.getBytes(StandardCharsets.UTF_8));
            try {
                data = cipher.doFinal(ct);    // 변조/바꿔치기 시 AEADBadTagException
            } catch (javax.crypto.AEADBadTagException e) {
                audit(actor, "PLAY_INTEGRITY_FAIL", callId, "GCM tag mismatch (" + path.getFileName() + ")");
                registry.counter("aicc_recording_integrity_fail_total").increment();
                log.error("AUDIT recording integrity FAIL call={} file={} - 변조 또는 다른 통화 파일", callId, path.getFileName());
                throw new SecurityException("Recording integrity check failed");
            }
        } else {
            data = Files.readAllBytes(path);
        }
        audit(actor, "PLAY_RECORDING", callId, "Playback authorized (" + path.getFileName() + ")");
        return data;
    }

    private void audit(String actor, String action, String target, String detail) {
        jdbc.update("INSERT INTO TB_AUDIT_LOG (ACTOR, ACTION, TARGET_ID, DETAIL) VALUES (?, ?, ?, ?)",
                actor, action, target, detail);
    }
}
