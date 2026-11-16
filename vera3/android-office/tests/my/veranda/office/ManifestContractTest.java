package my.veranda.office;

import java.nio.file.Path;
import javax.xml.parsers.DocumentBuilderFactory;
import org.w3c.dom.Element;
import org.w3c.dom.NodeList;

/** SDK-free regression for the Android 14 network-constrained JobScheduler contract. */
public final class ManifestContractTest {
    private static final String ANDROID = "http://schemas.android.com/apk/res/android";

    public static void main(String[] args) throws Exception {
        var factory = DocumentBuilderFactory.newInstance();
        factory.setNamespaceAware(true);
        factory.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true);
        var manifest = factory.newDocumentBuilder().parse(Path.of(args[0]).toFile());
        NodeList permissions = manifest.getElementsByTagName("uses-permission");
        boolean networkState = false;
        for (int i = 0; i < permissions.getLength(); i++) {
            Element permission = (Element) permissions.item(i);
            if ("android.permission.ACCESS_NETWORK_STATE".equals(permission.getAttributeNS(ANDROID, "name"))) {
                if (permission.hasAttributeNS(ANDROID, "maxSdkVersion"))
                    throw new AssertionError("Network-state permission must cover target SDK 35");
                networkState = true;
            }
        }
        if (!networkState) throw new AssertionError("Network-constrained RefreshJob requires ACCESS_NETWORK_STATE");
        System.out.println("PASS: Android 14+ JobScheduler network permission");
    }
}
