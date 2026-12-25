import os
import win32com.client

shell = win32com.client.Dispatch("Shell.Application")
names = []
for i in range(shell.Namespace(17).Items().Count):
    item = shell.Namespace(17).Items().Item(i)
    names.append(getattr(item, "Name", ""))
out = r"C:\Users\fhani\Documents\Code\FileTransferManager\spikes\s3_frozen_result.txt"
os.makedirs(os.path.dirname(out), exist_ok=True)
with open(out, "w", encoding="utf-8") as f:
    f.write("\n".join(names))
