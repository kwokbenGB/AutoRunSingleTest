import threading
import time


class ListenerTread(threading.Thread):
    def __init__(self):
        super().__init__()

    def run(self) -> None:
        while "1" != self.ele.attr("style").split("(")[1].split(")")[0]:
            time.sleep(15)
            print(self.ele.attr("style"))
        print("BTS包已完成上传")

    def start_listener(self, ele):
        self.ele = ele
        self._thread = threading.Thread(target=self.run())
        self._thread.start()
        self._thread.join()
