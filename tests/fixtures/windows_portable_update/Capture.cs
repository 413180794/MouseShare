using System;
using System.IO;
using System.Text;
class Capture {
    static int Main(string[] args) {
        try {
            string dir = AppDomain.CurrentDomain.BaseDirectory;
            string name = Environment.GetEnvironmentVariable("CASE_ID");
            if (name == null || name.Length != 3 || (name[0]!='o' && name[0]!='q') ||
                !Char.IsDigit(name[1]) || !Char.IsDigit(name[2])) return 10;
            using (var f = new FileStream(Path.Combine(dir,name+".txt"),FileMode.CreateNew,FileAccess.Write,FileShare.None))
            using (var w = new StreamWriter(f,new UTF8Encoding(false))) {
                w.WriteLine(Environment.CommandLine);
                w.WriteLine(Environment.CurrentDirectory);
                w.WriteLine(Environment.GetEnvironmentVariable("LOCALAPPDATA"));
                w.WriteLine(Environment.GetEnvironmentVariable("PYINSTALLER_RESET_ENVIRONMENT"));
                foreach(string a in args) w.WriteLine(a);
            }
            return 0;
        } catch { return 11; }
    }
}
