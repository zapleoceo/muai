package my.veranda.office;

import android.app.*;
import android.os.*;
import android.net.Uri;
import android.view.*;
import android.webkit.*;
import android.widget.*;

public final class LoginActivity extends Activity {
    private WebView web;
    private final java.util.List<Dialog> popups = new java.util.ArrayList<>();
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        LinearLayout root = new LinearLayout(this); root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(0, 48, 0, 24);
        Button done = new Button(this); done.setText("Вернуться к задачам");
        done.setOnClickListener(v -> finish()); root.addView(done);
        web = createWebView(); root.addView(web, new LinearLayout.LayoutParams(-1, 0, 1));
        setContentView(root); web.loadUrl(OfficeApi.ORIGIN + "/login");
    }
    private WebView createWebView() {
        WebView view = new WebView(this);
        view.getSettings().setJavaScriptEnabled(true);
        view.getSettings().setDomStorageEnabled(true);
        view.getSettings().setAllowFileAccess(false);
        view.getSettings().setAllowContentAccess(false);
        view.getSettings().setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        view.getSettings().setSupportMultipleWindows(true);
        CookieManager.getInstance().setAcceptCookie(true);
        view.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest request) {
                Uri uri = request.getUrl();
                String host = uri.getHost();
                return !"https".equals(uri.getScheme()) ||
                    !("dima.veranda.my".equals(host) || "oauth.telegram.org".equals(host));
            }
        });
        view.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onCreateWindow(WebView parent, boolean dialog, boolean gesture, Message message) {
                if (!gesture) return false;
                WebView popup = createWebView();
                Dialog window = new Dialog(LoginActivity.this);
                popups.add(window);
                window.setContentView(popup);
                window.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
                window.show();
                window.getWindow().setLayout(-1, -1);
                popup.setWebChromeClient(new WebChromeClient() {
                    @Override public void onCloseWindow(WebView closing) { window.dismiss(); }
                });
                window.setOnDismissListener(d -> { popup.destroy(); popups.remove(window); });
                ((WebView.WebViewTransport) message.obj).setWebView(popup);
                message.sendToTarget();
                return true;
            }
        });
        return view;
    }
    @Override public void onDestroy() {
        for (Dialog popup : new java.util.ArrayList<>(popups)) popup.dismiss();
        if (web != null) web.destroy();
        super.onDestroy();
    }
}
