// button component for ease

import './Button.css';

const Button = ({ id, icon, text, onClick }) => {
    return (
        <button className={'button'} id={id} onClick={onClick}>
            {text && <span className="button-text">{text}</span>}
            {icon && <span className="button-icon">{icon}</span>}
        </button>
    );
}

export { Button };