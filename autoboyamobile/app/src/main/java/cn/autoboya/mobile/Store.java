package cn.autoboya.mobile;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import java.security.KeyStore;
import java.util.Base64;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import org.json.JSONArray;
import org.json.JSONObject;

public final class Store {
    private final SharedPreferences p;
    public Store(Context context) { p=context.getSharedPreferences("boya_mobile",Context.MODE_PRIVATE); }
    public String text(String key,String fallback) { return p.getString(key,fallback); }
    public long number(String key,long fallback) { return p.getLong(key,fallback); }
    public boolean flag(String key,boolean fallback) { return p.getBoolean(key,fallback); }
    public void put(String key,String value) { p.edit().putString(key,value).commit(); }
    public void put(String key,long value) { p.edit().putLong(key,value).commit(); }
    public void put(String key,boolean value) { p.edit().putBoolean(key,value).commit(); }
    public JSONArray array(String key) { try { return new JSONArray(text(key,"[]")); } catch(Exception e) { return new JSONArray(); } }
    public String intent(int id) { return text("intent_"+text("username","00000000")+"_"+id,"want"); }
    public void intent(int id,String value) { put("intent_"+text("username","00000000")+"_"+id,value); }
    public String state(int id) { return text("state_"+text("username","00000000")+"_"+id,""); }
    public void state(int id,String value) { put("state_"+text("username","00000000")+"_"+id,value); }
    public void log(String message) {
        synchronized(Store.class) {
        JSONArray old=array("logs"), next=new JSONArray();
        next.put(Policy.format(System.currentTimeMillis())+"  "+message);
        for(int i=0;i<Math.min(99,old.length());i++) next.put(old.optString(i));
        put("logs",next.toString());
        }
    }
    private SecretKey secret() throws Exception {
        KeyStore ks=KeyStore.getInstance("AndroidKeyStore"); ks.load(null);
        if(!ks.containsAlias("boya_token")) {
            KeyGenerator g=KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES,"AndroidKeyStore");
            g.init(new KeyGenParameterSpec.Builder("boya_token",KeyProperties.PURPOSE_ENCRYPT|KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
            g.generateKey();
        }
        return (SecretKey)ks.getKey("boya_token",null);
    }
    public synchronized void saveSecure(String name,String token) throws Exception {
        Cipher c=Cipher.getInstance("AES/GCM/NoPadding"); c.init(Cipher.ENCRYPT_MODE,secret());
        byte[] encrypted=c.doFinal(token.getBytes(java.nio.charset.StandardCharsets.UTF_8));
        put("secure_"+name,Base64.getEncoder().encodeToString(c.getIV())+":"+Base64.getEncoder().encodeToString(encrypted));
    }
    public synchronized String loadSecure(String name) throws Exception {
        String saved=text("secure_"+name,""); if(saved.isEmpty()) return "";
        String[] bits=saved.split(":");
        Cipher c=Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.DECRYPT_MODE,secret(),new GCMParameterSpec(128,Base64.getDecoder().decode(bits[0])));
        return new String(c.doFinal(Base64.getDecoder().decode(bits[1])),java.nio.charset.StandardCharsets.UTF_8);
    }
    public static JSONObject object(JSONArray array,int index) { JSONObject j=array.optJSONObject(index); return j==null?new JSONObject():j; }
}
