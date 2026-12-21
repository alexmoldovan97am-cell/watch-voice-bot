package app.watchvoice;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.AudioTrack;
import android.media.MediaRecorder;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Base64;
import android.util.Log;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.Deque;

/**
 * Asculta continuu microfonul ceasului; cand vocea e foarte aproape (RMS peste prag),
 * inregistreaza fraza, o trimite la serverul tau vocal si reda raspunsul pe difuzor.
 */
public class ListenService extends Service {
    public static final String ACTION_START = "app.watchvoice.START";
    public static final String ACTION_STOP = "app.watchvoice.STOP";

    static volatile String STATUS = "Oprit";
    static volatile int LEVEL = 0;
    static volatile int GATE = 2500;   // RMS s16 la 16 kHz; peste el = vorba lipita de ceas

    private static final String TAG = "watchvoice";
    // YOUR server: put your VPS IP/domain here before building, or set it once without
    // rebuilding: adb shell am start -n app.watchvoice/.MainActivity --es url http://IP:9010/transcribe
    private static final String DEFAULT_URL = "http://192.168.1.10:9010/transcribe";
    private static final String CHANNEL = "listen";
    private static final int NOTIF_ID = 1;

    private static final int RATE = 16000;
    private static final int FRAME = 640;          // 20 ms s16 mono @ 16 kHz
    private static final int PREROLL = 10;         // 200 ms inainte de prag
    private static final int ONSET_FRAMES = 3;     // 60 ms peste prag ca sa porneasca
    private static final long HANG_MS = 700;       // liniste dupa care inchide fraza
    private static final int MIN_FRAME = 16000 * 2 * 4 / 10;  // 0.4 s
    private static final int MAX_FRAME = 16000 * 2 * 20;      // 20 s

    private volatile boolean running;
    private Thread worker;
    private AudioRecord rec;
    private PowerManager.WakeLock wakeLock;

    @Override
    public void onCreate() {
        super.onCreate();
        getSystemService(NotificationManager.class)
                .createNotificationChannel(new NotificationChannel(
                        CHANNEL, "Ascultare", NotificationManager.IMPORTANCE_LOW));
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            stopListening();
            stopSelf();
            return START_NOT_STICKY;
        }
        startForeground(NOTIF_ID, buildNotif());
        if (!running) {
            running = true;
            wakeLock = getSystemService(PowerManager.class)
                    .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "wearvoice:listen");
            wakeLock.acquire();
            worker = new Thread(this::loop, "listen");
            worker.start();
        }
        return START_STICKY;
    }

    private Notification buildNotif() {
        PendingIntent open = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        PendingIntent stop = PendingIntent.getService(this, 1,
                new Intent(this, ListenService.class).setAction(ACTION_STOP),
                PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, CHANNEL)
                .setContentTitle("Voce Bot")
                .setContentText("Asculta langa gura")
                .setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setOngoing(true)
                .setContentIntent(open)
                .addAction(new Notification.Action.Builder(
                        android.R.drawable.ic_media_pause, "Opreste", stop).build())
                .build();
    }

    private AudioRecord openRec() {
        int[] rates = {RATE, 48000};
        for (int rate : rates) {
            try {
                int min = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT);
                if (min <= 0) continue;
                AudioRecord r = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION,
                        rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
                        Math.max(min * 2, rate / 5));
                if (r.getState() == AudioRecord.STATE_INITIALIZED) return r;
                r.release();
            } catch (Exception e) {
                Log.w(TAG, "open " + rate + ": " + e);
            }
        }
        return null;
    }

    private void loop() {
        rec = openRec();
        if (rec == null) {
            STATUS = "Microfon indisponibil";
            running = false;
            stopSelf();
            return;
        }
        int rate = rec.getSampleRate();
        int step = Math.max(1, rate / RATE);      // 48000 -> 3
        int rawFrame = rate / 50 * 2;             // 20 ms la rata nativa
        byte[] raw = new byte[rawFrame];
        byte[] f16 = new byte[FRAME];
        Deque<byte[]> pre = new ArrayDeque<>();
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        boolean talking = false;
        int loud = 0;
        long lastLoud = 0;

        STATUS = "Ascult...";
        try {
            rec.startRecording();
        } catch (Exception e) {
            Log.e(TAG, "start: " + e);
            STATUS = "Microfon blocat";
            running = false;
            stopSelf();
            return;
        }

        while (running) {
            int n;
            try {
                n = rec.read(raw, 0, raw.length);
            } catch (Exception e) {
                sleep(50);
                continue;
            }
            if (n <= 0) {
                sleep(30);
                continue;
            }
            int m = down(raw, n, f16, step);
            int rms = rms(f16, m);
            LEVEL = rms;
            long now = System.currentTimeMillis();
            boolean loudFrame = rms >= GATE;

            if (!talking) {
                pre.addLast(Arrays.copyOf(f16, m));
                if (pre.size() > PREROLL) pre.removeFirst();
                loud = loudFrame ? loud + 1 : 0;
                if (loud >= ONSET_FRAMES) {
                    talking = true;
                    buf.reset();
                    for (byte[] p : pre) buf.write(p, 0, p.length);
                    pre.clear();
                    lastLoud = now;
                    STATUS = "Ascult...";
                }
            } else {
                buf.write(f16, 0, m);
                if (loudFrame) lastLoud = now;
                if (now - lastLoud >= HANG_MS || buf.size() >= MAX_FRAME) {
                    talking = false;
                    loud = 0;
                    byte[] pcm = buf.toByteArray();
                    pre.clear();
                    if (pcm.length >= MIN_FRAME) process(pcm);
                    else STATUS = "Prea scurt";
                }
            }
        }

        try {
            rec.stop();
        } catch (Exception ignored) {
        }
        rec.release();
        rec = null;
        STATUS = "Oprit";
    }

    private String serverUrl() {
        String u = getSharedPreferences("wv", MODE_PRIVATE).getString("url", DEFAULT_URL);
        return (u == null || u.isEmpty()) ? DEFAULT_URL : u;
    }

    private void process(byte[] pcm) {
        STATUS = "Trimit...";
        try {
            byte[] wav = wav(pcm);
            HttpURLConnection c = (HttpURLConnection) new URL(serverUrl()).openConnection();
            c.setConnectTimeout(10000);
            c.setReadTimeout(120000);
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "audio/wav");
            c.setFixedLengthStreamingMode(wav.length);
            c.getOutputStream().write(wav);
            c.getOutputStream().close();
            int code = c.getResponseCode();
            if (code != 200) {
                STATUS = "Eroare " + code;
                sleep(800);
                return;
            }
            JSONObject j = new JSONObject(readAll(c.getInputStream()));
            String text = j.optString("text");
            String reply = j.optString("reply");
            String b64 = j.optString("audio_b64");
            String shown = reply.isEmpty() ? text : reply;
            if (shown.isEmpty()) shown = "Nu am inteles";
            STATUS = shown.length() > 140 ? shown.substring(0, 140) + "..." : shown;
            if (!b64.isEmpty()) play(Base64.decode(b64, Base64.DEFAULT), j.optInt("rate", 48000));
            sleep(150);
        } catch (Exception e) {
            Log.w(TAG, "upload: " + e);
            STATUS = "Retea: " + e.getClass().getSimpleName();
            sleep(1000);
        }
    }

    private static void play(byte[] pcm, int rate) {
        AudioTrack tr = new AudioTrack.Builder()
                .setAudioAttributes(new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
                .setAudioFormat(new AudioFormat.Builder()
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setSampleRate(rate)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
                .setBufferSizeInBytes(pcm.length)
                .setTransferMode(AudioTrack.MODE_STATIC)
                .build();
        tr.write(pcm, 0, pcm.length);
        tr.play();
        sleep(pcm.length * 1000L / (2L * rate) + 200);
        try {
            tr.stop();
        } catch (Exception ignored) {
        }
        tr.release();
    }

    /** PCM s16le -> WAV (16 kHz mono). */
    private static byte[] wav(byte[] pcm) {
        ByteBuffer b = ByteBuffer.allocate(44 + pcm.length).order(ByteOrder.LITTLE_ENDIAN);
        b.put("RIFF".getBytes(StandardCharsets.US_ASCII)).putInt(36 + pcm.length);
        b.put("WAVEfmt ".getBytes(StandardCharsets.US_ASCII)).putInt(16)
                .putShort((short) 1).putShort((short) 1)
                .putInt(RATE).putInt(RATE * 2).putShort((short) 2).putShort((short) 16);
        b.put("data".getBytes(StandardCharsets.US_ASCII)).putInt(pcm.length);
        b.put(pcm);
        return b.array();
    }

    /** Rata nativa -> 16 kHz s16 mono: media a 'step' esantioane. Intoarce bytes scrisi. */
    private static int down(byte[] in, int n, byte[] out, int step) {
        int samples = n / 2;
        int o = 0;
        for (int i = 0; i + step <= samples && o + 2 <= out.length; i += step) {
            int s = 0;
            for (int k = 0; k < step; k++) {
                int idx = 2 * (i + k);
                s += (short) ((in[idx] & 0xff) | (in[idx + 1] << 8));
            }
            short v = (short) (s / step);
            out[o++] = (byte) v;
            out[o++] = (byte) (v >> 8);
        }
        return o;
    }

    private static int rms(byte[] b, int n) {
        long s = 0;
        int count = n / 2;
        for (int i = 0; i + 1 < n; i += 2) {
            int v = (short) ((b[i] & 0xff) | (b[i + 1] << 8));
            s += (long) v * v;
        }
        return (int) Math.sqrt(s / Math.max(1, count));
    }

    private static String readAll(InputStream in) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] b = new byte[8192];
        int n;
        while ((n = in.read(b)) > 0) out.write(b, 0, n);
        return out.toString("UTF-8");
    }

    private void stopListening() {
        running = false;
        if (rec != null) {
            try {
                rec.stop();
            } catch (Exception ignored) {
            }
        }
        if (worker != null) {
            try {
                worker.join(3000);
            } catch (InterruptedException ignored) {
            }
            worker = null;
        }
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        stopForeground(STOP_FOREGROUND_REMOVE);
        STATUS = "Oprit";
    }

    private static void sleep(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
        }
    }

    @Override
    public void onDestroy() {
        stopListening();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
