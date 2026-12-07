package com.und.rcs.tablet

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.MotionEvent
import android.webkit.JavascriptInterface
import android.view.View
import android.view.WindowManager
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private val handler = Handler(Looper.getMainLooper())
    private var dialog: AlertDialog? = null        // 지금 떠 있는 설정/오류 창 (중복 표시 방지)
    private var currentUrl: String = ""
    private var currentId: String = ""

    // 빌드 flavor 로 결정: "location"(위치별 태블릿) / "console"(관리자 콘솔) / "robot"(로봇 부착 태블릿)
    private val isConsole: Boolean get() = BuildConfig.APP_MODE == "console"
    private val isLocation: Boolean get() = BuildConfig.APP_MODE == "location"

    // 모드별로 기억할 번호 — 위치 태블릿은 슬롯 번호, 로봇 태블릿은 로봇 ID (콘솔은 없음)
    private val idKey: String get() = if (isLocation) "slot_number" else "robot_id"
    private val idLabel: String get() = if (isLocation) "작업 위치 슬롯 번호" else "로봇 ID"
    private val idHint: String get() = if (isLocation) "예: 1, 2, 3 … (위치마다 다른 번호)" else "예: 1, 2, 3 … (로봇 ID)"

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        // 화면 항상 켜두기 (WakeLock 대신 FLAG 사용)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        webView = WebView(this)
        // 화면 왼쪽 위 모서리 3초 길게 누르기 → 앱 설정(서버 주소·슬롯 번호). 현장 IP 변경용.
        val dp = resources.displayMetrics.density
        val hotspot = View(this).apply {
            layoutParams = FrameLayout.LayoutParams((72 * dp).toInt(), (72 * dp).toInt(), Gravity.TOP or Gravity.START)
            val openAfterHold = Runnable { openSettingsDialog() }
            setOnTouchListener { _, ev ->
                when (ev.action) {
                    MotionEvent.ACTION_DOWN -> handler.postDelayed(openAfterHold, 3000)
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> handler.removeCallbacks(openAfterHold)
                }
                // 짧은 탭은 그대로 웹 화면으로 전달 (제목 영역 동작 유지)
                val copy = MotionEvent.obtain(ev)
                webView.dispatchTouchEvent(copy)
                copy.recycle()
                true
            }
        }
        setContentView(FrameLayout(this).apply {
            addView(webView, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
            addView(hotspot)
        })

        // 전체화면
        hideSystemUI()

        webView.addJavascriptInterface(AndroidBridge(), "Android")

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            cacheMode = WebSettings.LOAD_NO_CACHE
            mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
            mediaPlaybackRequiresUserGesture = false
        }

        val prefs = getSharedPreferences("config", Context.MODE_PRIVATE)
        val serverUrl = prefs.getString("server_url", "") ?: ""

        if (isConsole) {
            // 관리자 콘솔 — 서버 주소만 필요
            if (serverUrl.isEmpty()) {
                showConfigDialog(prefs) { url, id -> loadPage(url, id) }
            } else {
                loadPage(serverUrl, "")
            }
        } else {
            // 위치 태블릿(슬롯 번호) / 로봇 부착 태블릿(로봇 ID) — 서버 주소 + 번호
            val savedId = prefs.getString(idKey, "") ?: ""
            if (serverUrl.isEmpty() || savedId.isEmpty()) {
                showConfigDialog(prefs) { url, id -> loadPage(url, id) }
            } else {
                loadPage(serverUrl, savedId)
            }
        }
    }

    private fun loadPage(serverUrl: String, id: String) {
        currentUrl = serverUrl
        currentId = id
        handler.removeCallbacks(autoRetry)
        webView.webViewClient = object : WebViewClient() {
            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                // 메인 페이지를 못 불러옴 = 서버 주소가 틀렸거나 서버/와이파이 문제 → 설정 바꿀 수 있는 창
                if (request.isForMainFrame) {
                    view.loadData("<html><body style='background:#0e1118'></body></html>", "text/html", "utf-8")
                    showConnectError(error.description?.toString() ?: "")
                }
            }
        }
        val base = serverUrl.trimEnd('/')
        val url = when {
            isConsole -> "$base/api/dispatch/console"
            isLocation -> "$base/api/dispatch/tablet/$id"   // 슬롯 → 서버가 POI 매핑 (미설정이면 설정 화면)
            else -> "$base/api/dispatch/robot-tablet/$id"
        }
        webView.loadUrl(url)
    }

    // 서버 접속 실패 창이 떠 있는 동안 10초마다 자동 재시도 (서버 PC가 태블릿보다 늦게 켜지는 경우)
    private val autoRetry = Runnable {
        if (currentUrl.isNotEmpty()) {
            dialog?.dismiss()
            dialog = null
            loadPage(currentUrl, currentId)
        }
    }

    private fun showConnectError(reason: String) {
        if (dialog?.isShowing == true) return
        val prefs = getSharedPreferences("config", Context.MODE_PRIVATE)
        val idLine = if (isConsole) "" else "\n$idLabel: ${prefs.getString(idKey, "")}"
        dialog = AlertDialog.Builder(this)
            .setTitle("서버에 접속할 수 없습니다")
            .setMessage(
                "서버 주소: $currentUrl$idLine\n\n" +
                "· 태블릿 Wi-Fi 가 현장 망에 연결돼 있는지\n" +
                "· 서버 주소(IP)가 맞는지 확인하세요.\n\n" +
                "10초마다 자동으로 다시 시도합니다." +
                (if (reason.isNotEmpty()) "\n($reason)" else "")
            )
            .setCancelable(false)
            .setPositiveButton("다시 시도") { _, _ ->
                dialog = null
                loadPage(currentUrl, currentId)
            }
            .setNegativeButton("설정 변경 (IP · 슬롯)") { _, _ ->
                dialog = null
                handler.removeCallbacks(autoRetry)
                openSettingsDialog()
            }
            .show()
        handler.postDelayed(autoRetry, 10_000)
    }

    private fun openSettingsDialog() {
        handler.removeCallbacks(autoRetry)
        dialog?.dismiss()
        dialog = null
        val prefs = getSharedPreferences("config", Context.MODE_PRIVATE)
        showConfigDialog(prefs) { url, id -> loadPage(url, id) }
    }

    private fun showConfigDialog(
        prefs: SharedPreferences,
        onConfirm: (String, String) -> Unit
    ) {
        val dp = resources.displayMetrics.density
        val pad = (24 * dp).toInt()

        val layout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
        }

        fun label(text: String) = TextView(this).apply {
            this.text = text
            textSize = 16f
            setPadding(0, (8 * dp).toInt(), 0, (4 * dp).toInt())
        }

        val etUrl = EditText(this).apply {
            setText(prefs.getString("server_url", "http://192.168.30.36:8002"))
            hint = "http://서버IP:8002"
            textSize = 18f
        }
        layout.addView(label("서버 주소"))
        layout.addView(etUrl)

        // 위치/로봇 태블릿 모드일 때만 번호 입력란 표시
        val etId: EditText? = if (!isConsole) {
            EditText(this).apply {
                setText(prefs.getString(idKey, ""))
                hint = idHint
                textSize = 22f
                inputType = android.text.InputType.TYPE_CLASS_NUMBER
            }.also {
                layout.addView(label(idLabel))
                layout.addView(it)
            }
        } else null

        val title = when {
            isConsole -> "관리자 콘솔 설정"
            isLocation -> "위치 태블릿 설정"
            else -> "로봇 태블릿 설정"
        }

        val hasSaved = (prefs.getString("server_url", "") ?: "").isNotEmpty() &&
            (isConsole || (prefs.getString(idKey, "") ?: "").isNotEmpty())
        val builder = AlertDialog.Builder(this)
            .setTitle(title)
            .setView(layout)
            .setCancelable(false)
        if (hasSaved) {
            // 실수로 열었을 때 — 저장된 값 그대로 다시 접속
            builder.setNegativeButton("취소") { _, _ ->
                dialog = null
                loadPage(prefs.getString("server_url", "") ?: "", prefs.getString(idKey, "") ?: "")
            }
        }
        dialog = builder
            .setPositiveButton("시작") { _, _ ->
                dialog = null
                val url = etUrl.text.toString().trim().trimEnd('/')
                val id = etId?.text?.toString()?.trim() ?: ""
                val ok = url.isNotEmpty() && (isConsole || id.isNotEmpty())
                if (ok) {
                    val edit = prefs.edit().putString("server_url", url)
                    if (!isConsole) edit.putString(idKey, id)
                    edit.apply()
                    onConfirm(url, id)
                } else {
                    showConfigDialog(prefs, onConfirm)
                }
            }
            .setNeutralButton("설정 초기화") { _, _ ->
                dialog = null
                prefs.edit().clear().apply()
                showConfigDialog(prefs, onConfirm)
            }
            .show()
    }

    private fun hideSystemUI() {
        @Suppress("DEPRECATION")
        window.decorView.systemUiVisibility = (
            View.SYSTEM_UI_FLAG_FULLSCREEN or
            View.SYSTEM_UI_FLAG_HIDE_NAVIGATION or
            View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
        )
    }

    inner class AndroidBridge {
        @JavascriptInterface
        fun openSettings() {
            runOnUiThread { openSettingsDialog() }
        }

        @JavascriptInterface
        fun goHome() {
            runOnUiThread {
                val intent = Intent(Intent.ACTION_MAIN).apply {
                    addCategory(Intent.CATEGORY_HOME)
                    flags = Intent.FLAG_ACTIVITY_NEW_TASK
                }
                startActivity(intent)
            }
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) hideSystemUI()
    }
}
