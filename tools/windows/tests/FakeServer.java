// Stand-in for the three servers: opens the same ports, and takes a second to "save" when it's stopped.
import java.net.*; import java.nio.file.*; import java.util.*;
public class FakeServer {
    static void run(String name, int... ports) throws Exception {
        List<ServerSocket> open = new ArrayList<>();
        Files.deleteIfExists(Path.of("saved.txt"));
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            try { Thread.sleep(1000); Files.writeString(Path.of("saved.txt"), name); } catch (Exception e) { }
            System.out.println(name + " saved");
        }));
        System.out.println(name + " starts, java.home " + System.getProperty("java.home") + ", heap "
            + Runtime.getRuntime().maxMemory() / 1048576 + " MB, share " + System.getenv("LOCALAPPDATA"));
        Thread.sleep(1500);
        for (int p : ports) open.add(new ServerSocket(p));
        Thread.sleep(Long.MAX_VALUE);
    }
}
