package cn.autoboya.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.graphics.BitmapFactory;
import android.os.Bundle;
import android.text.InputType;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Spinner;
import android.widget.ArrayAdapter;
import android.widget.TextView;
import java.util.Base64;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONObject;

public final class LoginActivity extends Activity {
    private EditText username,password,captcha,license;
    private Spinner campus;
    private ImageView image;
    private Button submit;
    private TextView status;
    private boolean challenge=false,busy=false;
    private String licenseCode="";
    private final ExecutorService worker=Executors.newSingleThreadExecutor();
    public void onCreate(Bundle b) {
        super.onCreate(b);getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        Store s=new Store(this);
        if(getIntent().getBooleanExtra("new_account",false))showLicense();
        else showLogin(false);
    }
    private LinearLayout form(String heading,String message) {
        LinearLayout form=new LinearLayout(this);form.setOrientation(LinearLayout.VERTICAL);form.setPadding(32,64,32,40);form.setFitsSystemWindows(true);
        if(android.os.Build.VERSION.SDK_INT>=30)form.setOnApplyWindowInsetsListener((v,insets)->{android.graphics.Insets bars=insets.getInsets(android.view.WindowInsets.Type.systemBars());v.setPadding(32+bars.left,32+bars.top,32+bars.right,32+bars.bottom);return insets;});
        TextView title=new TextView(this);title.setText(heading);title.setTextSize(26);form.addView(title);
        TextView info=new TextView(this);info.setText(message);info.setPadding(0,24,0,24);form.addView(info);
        ScrollView scroll=new ScrollView(this);scroll.addView(form);setContentView(scroll);form.requestApplyInsets();return form;
    }
    private void showLicense() {
        challenge=false;licenseCode="";
        LinearLayout form=form("更改学号","输入管理员提供的 8 位许可码，区分大小写，每整点更新。");
        license=new EditText(this);license.setHint("8 位许可码");license.setSingleLine(true);license.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);form.addView(license);
        status=new TextView(this);status.setPadding(0,20,0,20);form.addView(status);
        submit=new Button(this);submit.setText("验证许可码");form.addView(submit);
        submit.setOnClickListener(v->{if(busy)return;final String entered=license.getText().toString();JSONObject args=new JSONObject();try{args.put("code",entered);}catch(Exception ignored){}busy=true;submit.setEnabled(false);status.setText("正在验证…");worker.execute(()->{JSONObject result=Engine.call(this,"license",args);runOnUiThread(()->{if(isFinishing()||isDestroyed())return;busy=false;submit.setEnabled(true);if(result.optBoolean("ok")){licenseCode=entered;license.setText("");showLogin(true);}else status.setText(result.optString("message","许可码错误"));});});});
        Button back=new Button(this);back.setText("返回");back.setOnClickListener(v->finish());form.addView(back);
    }
    private void showLogin(boolean allowNew) {
        challenge=false;
        LinearLayout form=form("学校登录",allowNew?"填写新学号与学校密码。":"登录无需许可码；更改学号时才需要。");
        username=new EditText(this);username.setHint("学号");username.setInputType(InputType.TYPE_CLASS_NUMBER);username.setText(new Store(this).text("username","00000000"));username.setEnabled(allowNew);form.addView(username);
        password=new EditText(this);password.setHint("学校统一身份认证密码");password.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);form.addView(password);
        campus=new Spinner(this);campus.setAdapter(new ArrayAdapter<String>(this,android.R.layout.simple_spinner_dropdown_item,new String[]{"北京","杭州"}));campus.setSelection("杭州".equals(new Store(this).text("campus","北京"))?1:0);form.addView(campus);
        image=new ImageView(this);image.setAdjustViewBounds(true);form.addView(image,new LinearLayout.LayoutParams(-1,180));image.setVisibility(View.GONE);
        captcha=new EditText(this);captcha.setHint("验证码");form.addView(captcha);captcha.setVisibility(View.GONE);
        status=new TextView(this);status.setPadding(0,20,0,20);form.addView(status);
        submit=new Button(this);submit.setText("登录");submit.setOnClickListener(v->send());form.addView(submit);
        Button reset=new Button(this);reset.setText("重新填写");reset.setOnClickListener(v->{if(!busy)showLogin(!licenseCode.isEmpty());});form.addView(reset);
        Button add=new Button(this);add.setText("更改学号");add.setOnClickListener(v->{if(!busy)showLicense();});form.addView(add);
        Button back=new Button(this);back.setText("返回首页");back.setOnClickListener(v->finish());form.addView(back);
    }
    private void send() {
        if(busy)return;JSONObject args=new JSONObject();String command=challenge?"captcha":"login";
        try {
            if(challenge)args.put("captcha",captcha.getText().toString());
            else {
                args.put("username",username.getText().toString());args.put("password",password.getText().toString());
                args.put("campus",campus.getSelectedItem().toString());args.put("license_code",licenseCode);
                new Store(this).put("campus",campus.getSelectedItem().toString());
            }
        } catch(Exception ignored) {}
        busy=true;submit.setEnabled(false);status.setText("正在连接学校，请稍候…");
        worker.execute(()->{
            JSONObject result=Engine.call(this,command,args);
            runOnUiThread(()->{
                if(isFinishing()||isDestroyed())return;busy=false;submit.setEnabled(true);status.setText(result.optString("message"));
                if(result.optBoolean("license_required")){showLicense();return;}
                if(result.optBoolean("captcha")) {
                    challenge=true;username.setEnabled(false);password.setEnabled(false);password.setText("");campus.setEnabled(false);
                    image.setVisibility(View.VISIBLE);captcha.setVisibility(View.VISIBLE);captcha.setText("");submit.setText("提交验证码");
                    try{byte[] bytes=Base64.getDecoder().decode(result.getString("image"));image.setImageBitmap(BitmapFactory.decodeByteArray(bytes,0,bytes.length));}
                    catch(Exception e){status.setText("验证码图片无法显示，请重新登录");}
                } else if(result.optBoolean("ok")) {
                    password.setText("");licenseCode="";
                    new AlertDialog.Builder(this).setTitle("登录成功").setMessage("刷新课程，排除不想报的课，再启动监测。")
                            .setPositiveButton("返回",(d,n)->finish()).show();
                }
            });
        });
    }
    public void onDestroy(){worker.shutdown();super.onDestroy();}
}
