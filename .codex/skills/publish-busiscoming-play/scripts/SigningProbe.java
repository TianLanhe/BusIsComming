import java.io.Reader;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.*;
import java.security.cert.Certificate;
import java.util.*;
import java.util.jar.*;

/** 本機簽名驗證；只輸出憑證雜湊，不輸出設定值或憑證身份。 */
class SigningProbe {
    static String digest(Certificate cert) throws Exception {
        return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(cert.getEncoded()));
    }

    public static void main(String[] args) {
        try {
            Path config = Path.of(args[0]);
            Properties p = new Properties();
            try (Reader reader = Files.newBufferedReader(config, StandardCharsets.UTF_8)) { p.load(reader); }
            for (String field : List.of("storeFile", "storePassword", "keyAlias", "keyPassword")) {
                if (p.getProperty(field) == null || p.getProperty(field).isEmpty())
                    throw new IllegalArgumentException("Missing signing field");
            }
            Path store = Path.of(p.getProperty("storeFile"));
            if (!store.isAbsolute()) store = config.toAbsolutePath().getParent().resolve(store);
            KeyStore ks = KeyStore.getInstance(store.toFile(), p.getProperty("storePassword").toCharArray());
            String alias = p.getProperty("keyAlias");
            Key key = ks.getKey(alias, p.getProperty("keyPassword").toCharArray());
            if (!(key instanceof PrivateKey)) throw new IllegalArgumentException("Private key unavailable");
            Certificate cert = ks.getCertificate(alias);
            String expected = digest(cert);
            String algorithm = switch (key.getAlgorithm()) {
                case "RSA" -> "SHA256withRSA";
                case "EC" -> "SHA256withECDSA";
                case "DSA" -> "SHA256withDSA";
                default -> key.getAlgorithm();
            };
            Signature signer = Signature.getInstance(algorithm);
            byte[] probe = "BusIsComing upload key probe".getBytes(StandardCharsets.UTF_8);
            signer.initSign((PrivateKey) key); signer.update(probe);
            byte[] signature = signer.sign();
            signer.initVerify(cert); signer.update(probe);
            if (!signer.verify(signature)) throw new SecurityException("Probe signature invalid");
            if (args.length > 1) {
                int checked = 0;
                try (JarFile jar = new JarFile(args[1], true)) {
                    for (JarEntry entry : Collections.list(jar.entries())) {
                        if (entry.isDirectory() || entry.getName().startsWith("META-INF/")) continue;
                        try (var stream = jar.getInputStream(entry)) {
                            stream.transferTo(java.io.OutputStream.nullOutputStream());
                        }
                        CodeSigner[] signers = entry.getCodeSigners();
                        if (signers == null || signers.length != 1 ||
                            !digest(signers[0].getSignerCertPath().getCertificates().get(0)).equals(expected))
                            throw new SecurityException("Unexpected or missing bundle signer");
                        checked++;
                    }
                }
                if (checked == 0) throw new SecurityException("Empty bundle");
            }
            System.out.println(expected);
        } catch (Exception e) {
            System.err.println("Signing validation failed: " + e.getClass().getSimpleName());
            System.exit(1);
        }
    }
}
