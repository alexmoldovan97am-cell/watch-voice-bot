package app.watchvoice;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.os.Handler;
import android.widget.Button;
import android.widget.SeekBar;
import android.widget.TextView;

import java.util.ArrayList;

public class MainActivity extends Activity {
    private static final int REQ = 1;

    private TextView status;
    private TextView level;
    private Button toggle;
    private SharedPreferences p;
    private boolean running;

    private final Handler tick = new Handler();
    private final Runnable ui = new Runnable() {
        @Override
        public void run() {
            status.setText(ListenService.STATUS);
            level.setText("nivel " + ListenService.LEVEL + "  prag " + ListenService.GATE);
            tick.postDelayed(this, 150);
        }
    };

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        setContentView(R.layout.activity_main);
        status = findViewById(R.id.status);
        level = findViewById(R.id.level);
        toggle = findViewById(R.id.toggle);
        SeekBar gate = findViewById(R.id.gate);

        p = getSharedPreferences("wv", MODE_PRIVATE);
        // set the server once without rebuilding:
        // adb shell am start -n app.watchvoice/.MainActivity --es url http://IP:9010/transcribe
        String extra = getIntent() != null ? getIntent().getStringExtra("url") : null;
        if (extra != null && !extra.trim().isEmpty()) {
            p.edit().putString("url", extra.trim()).apply();
        }
        running = p.getBoolean("running", false);
        gate.setMax(14500);
        gate.setProgress(p.getInt("gate", 2500) - 500);
        ListenService.GATE = gate.getProgress() + 500;
        gate.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override
            public void onProgressChanged(SeekBar s, int v, boolean u) {
                int g = v + 500;
                ListenService.GATE = g;
                p.edit().putInt("gate", g).apply();
            }

            @Override
            public void onStartTrackingTouch(SeekBar s) {
            }

            @Override
            public void onStopTrackingTouch(SeekBar s) {
            }
        });

        toggle.setOnClickListener(v -> {
            if (running) stop();
            else ensurePerms();
        });
        if (running) start();
        else status.setText("Oprit");
        render();
        tick.postDelayed(ui, 150);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        tick.removeCallbacksAndMessages(null);
    }

    private void ensurePerms() {
        ArrayList<String> need = new ArrayList<>();
        for (String perm : new String[]{Manifest.permission.RECORD_AUDIO,
                Manifest.permission.POST_NOTIFICATIONS}) {
            if (checkSelfPermission(perm) != PackageManager.PERMISSION_GRANTED) need.add(perm);
        }
        if (need.isEmpty()) start();
        else requestPermissions(need.toArray(new String[0]), REQ);
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] res) {
        if (code == REQ && checkSelfPermission(Manifest.permission.RECORD_AUDIO)
                == PackageManager.PERMISSION_GRANTED) {
            start();
        } else {
            status.setText("Fara microfon");
        }
    }

    private void start() {
        startForegroundService(new Intent(this, ListenService.class)
                .setAction(ListenService.ACTION_START));
        running = true;
        p.edit().putBoolean("running", true).apply();
        render();
    }

    private void stop() {
        startService(new Intent(this, ListenService.class)
                .setAction(ListenService.ACTION_STOP));
        running = false;
        p.edit().putBoolean("running", false).apply();
        render();
    }

    private void render() {
        toggle.setText(running ? "Opreste" : "Porneste");
    }
}
