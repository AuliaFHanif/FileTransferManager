import os
from PySide6.QtWidgets import QApplication, QMainWindow, QLabel

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
app = QApplication([])
window = QMainWindow()
window.setWindowTitle("FileTransferManager spike")
window.resize(640, 360)
label = QLabel("FileTransferManager spike", window)
label.setGeometry(20, 20, 300, 40)
window.show()
app.processEvents()
window.grab().save(os.path.join(os.path.dirname(__file__), "s1_hello.png"))
