import sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from admin_auth import AdminAuth
from postgis_connections import PostgisConnectionStore

class ResetTests(unittest.TestCase):
    def test_reset_preserves_postgis_and_invalidates_sessions(self):
        with tempfile.TemporaryDirectory() as root:
            auth=AdminAuth(Path(root));auth.set_credentials('before','old_password')
            store=PostgisConnectionStore(Path(root),auth._key)
            store.save(dict(id='test',name='Test',host='localhost',port='5432',database='test',username='test',password='test_password'))
            token=auth.create_session('before')
            auth.reset_credentials('after','new_password')
            self.assertEqual(store.get('test')['password'],'test_password')
            self.assertFalse(auth.verify_session(token))
            self.assertTrue(auth.authenticate('after','new_password'))
    def test_invalid_credentials_preserve_key_and_connections(self):
        with tempfile.TemporaryDirectory() as root:
            auth=AdminAuth(Path(root));auth.set_credentials('before','old_password')
            store=PostgisConnectionStore(Path(root),auth._key);store._write([])
            key=auth._key()
            with self.assertRaises(ValueError):auth.reset_credentials('after','short')
            self.assertEqual(auth._key(),key)
            self.assertEqual(store.list(),[])
            self.assertTrue(auth.authenticate('before','old_password'))

if __name__=='__main__':unittest.main()
