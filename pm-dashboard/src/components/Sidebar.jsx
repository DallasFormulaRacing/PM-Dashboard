// sidebar present on all pages with links and logo and user name and sign out 

import {useState} from 'react';
import {Link} from 'react-router-dom';
import { Button } from './Button';
import { BsArrowBarLeft, BsArrowBarRight, BsBoxArrowRight } from 'react-icons/bs';
import './Sidebar.css';
import { useAuth } from '../auth/AuthContext';

const Sidebar = ({user}) => {

    // states
    const [isOpen, setOpen] = useState(true); // check if sidebar is open or closed
    const { logout } = useAuth(); // get logout function from auth context

    return (
        <div className={`sidebar${isOpen ? '' : ' sidebar-collapsed'}`}>
            <div className="logo">
            </div>
            <Button id="toggle-button" icon={isOpen ? <BsArrowBarLeft /> : <BsArrowBarRight />} onClick={() => setOpen(!isOpen)} />
            <div className={`sidebar-content ${isOpen ? 'open' : 'closed'}`}>
                <div className="user-info">
                    <p>Welcome, <br></br>{user.name}</p>
                </div>
                <hr></hr>
                <div className="links">
                    <Link to="/">COMMS</Link>
                    <Link to="/chatbot">CHATBOT</Link>
                    <Link to="/resources">RESOURCES</Link>
                </div>
                <hr></hr>
                <Button id="sign-out-button" icon={<BsBoxArrowRight />} text="SIGN OUT" onClick={() => { logout(); }} />
            </div>
        </div>
        
    );
};

export default Sidebar;