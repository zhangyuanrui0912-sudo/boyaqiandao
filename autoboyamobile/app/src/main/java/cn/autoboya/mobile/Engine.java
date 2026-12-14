package cn.autoboya.mobile;

import android.content.Context;
import com.chaquo.python.Python;
import com.chaquo.python.PyObject;
import com.chaquo.python.android.AndroidPlatform;
import org.json.JSONObject;

public final class Engine {
    private static PyObject module;
    public static synchronized JSONObject call(Context context,String command,JSONObject args) {
        try {
            Context app=context.getApplicationContext();
            if (!Python.isStarted()) Python.start(new AndroidPlatform(app));
            if(module==null) {
                module=Python.getInstance().getModule("mobile_engine");
                module.callAttr("initialize",new java.io.File(app.getFilesDir(),"core").getAbsolutePath(),new Bridge(app));
            }
            return new JSONObject(module.callAttr("dispatch",command,args==null?"{}":args.toString()).toString());
        } catch(Exception e) {
            new Store(context).put("error","Python 组件运行异常，请查看记录");
            new Store(context).log("组件异常："+e.getClass().getSimpleName());
            JSONObject result=new JSONObject();
            try { result.put("ok",false); result.put("message","运行组件异常："+e.getClass().getSimpleName()); } catch(Exception ignored) {}
            return result;
        }
    }
    private Engine() {}
}
